"""定时任务调度（DESIGN.md 4.2）。

进程内的简单调度器：每个作业有固定间隔，上次运行时间存在本地库（重启后不会立刻重跑）。
作业本身尽量是确定性代码，只在需要判断时才唤醒 agent。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable

from .adapters.base import AdapterError
from .store import Store, utcnow

log = logging.getLogger(__name__)


@dataclass
class Job:
    name: str
    interval: timedelta
    fn: Callable[[datetime], Any]


class Scheduler:
    def __init__(self, store: Store, jobs: list[Job]):
        self.store = store
        self.jobs = jobs

    def tick(self, now: datetime | None = None) -> list[str]:
        """运行所有到期的作业，返回本次运行的作业名。单个作业失败不影响其他作业。"""
        now = now or utcnow()
        ran = []
        for job in self.jobs:
            last = self.store.kv_get(f"job:{job.name}")
            if last and datetime.fromisoformat(last) + job.interval > now:
                continue
            try:
                job.fn(now)
            except Exception:  # noqa: BLE001 —— 调度器要兜住所有作业异常
                log.exception("定时作业 %s 失败", job.name)
            self.store.kv_set(f"job:{job.name}", now.isoformat())
            ran.append(job.name)
        return ran


def radar_job(app: Any, memory: Any, dispatcher: Any) -> Callable[[datetime], None]:
    """选品雷达：调研要访问外网、十几秒到一两分钟，放到后台线程跑，不卡住审批等其他作业；同一时间只跑一轮。"""
    import threading
    from .radar import run_due
    lock = threading.Lock()
    submit = (lambda task_id, prompt: dispatcher._submit(task_id, prompt, resume=False)) if dispatcher else None

    def work(now: datetime) -> None:
        try:
            run_due(app, memory, submit, now)
        except Exception:  # noqa: BLE001
            log.exception("选品雷达运行失败")
        finally:
            lock.release()

    def run(now: datetime) -> None:
        if lock.acquire(blocking=False):
            threading.Thread(target=work, args=(now,), daemon=True).start()

    return run


def health_check_job(store: Store, feishu: Any, owner_open_id: str, miaoshou: Any) -> Callable[[datetime], None]:
    """适配器每日健康检查（DESIGN.md 6.5）：只读冒烟，失败当天告警一次。"""

    def run(now: datetime) -> None:
        try:
            shops = miaoshou.list_shops("tiktok")
            store.kv_set("health:miaoshou", f"ok {now.isoformat()} shops={len(shops)}")
        except AdapterError as e:
            store.kv_set("health:miaoshou", f"fail {now.isoformat()} {e}")
            day = now.strftime("%Y-%m-%d")
            if store.kv_get("health:miaoshou:alerted") != day:
                text = f"妙手接口健康检查失败（{e.category.value}）：{e}。相关写操作会失败，请检查凭据、IP 白名单或接口变更。"
                msg_id = feishu.send_text(owner_open_id, text)
                store.log_message({"message_id": msg_id, "chat_type": "p2p", "content": text}, "outbound")
                store.kv_set("health:miaoshou:alerted", day)

    return run


def _beat(app: Any, now: datetime) -> None:
    app.store.kv_set("serve:heartbeat", now.isoformat())
    cu = app.settings.computer_use  # 任务服务手里这份配置才是真正生效的，控制台照它决定能不能在本地批
    app.store.kv_set("serve:agent_can_click", "1" if cu.enabled or cu.applescript else "0")


def build_jobs(app: Any, memory: Any, miaoshou: Any | None, intake: Any = None) -> list[Job]:
    jobs = [
        *([Job("intake_flush", timedelta(seconds=5), lambda now: intake.flush(now))] if intake else []),
        Job("approval_sweep", timedelta(minutes=1), lambda now: app.approvals.sweep(now)),
        Job("console_decisions", timedelta(seconds=1), lambda now: app.approvals.run_console_decisions(now)),
        Job("approval_cards", timedelta(seconds=5), lambda now: app.approvals.flush_cards(now)),
        Job("board_flush", timedelta(seconds=5), lambda now: app.board.flush(now, seconds=5)),
        Job("board_export", timedelta(seconds=30), lambda now: app.board.export_logs()),
        Job("board_pull", timedelta(seconds=60), lambda now: app.board.pull_changes(app.tasks)),
        Job("followups", timedelta(minutes=1), lambda now: app.followups.run_due(now)),
        Job("rejection_digest", timedelta(days=7), lambda now: memory.rejection_digest(days=7, now=now)),
        Job("recall_prune", timedelta(days=1),
            lambda now: app.store.prune_recalls(app.settings.recall_retention_days, now)),
    ]
    from .daily_report import DailyReport
    report = DailyReport(app, app.settings.daily_report, getattr(intake, "dispatcher", None))
    jobs.append(Job("daily_report", timedelta(minutes=10),
                    lambda now: (lambda day: report.run(day) if day else None)(report.due(now))))
    jobs.append(Job("radar", timedelta(seconds=30), radar_job(app, memory, getattr(intake, "dispatcher", None))))
    jobs.append(Job("serve_heartbeat", timedelta(seconds=20), lambda now: _beat(app, now)))
    if miaoshou is not None and getattr(app, "shadow", None) is not None:
        jobs.append(Job("shadow_collect_publish", timedelta(hours=1), lambda now: app.shadow.collect_publish(miaoshou, now)))
    if miaoshou is not None:
        jobs.append(Job("health_miaoshou", timedelta(days=1),
                        health_check_job(app.store, app.feishu, app.settings.feishu.owner_open_id, miaoshou)))
    return jobs
