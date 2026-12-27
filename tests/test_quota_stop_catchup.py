"""不漏活：额度用完到点接着跑、叫停在跑的任务、补收离线期间的飞书消息。"""

import json
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from ecom_twin import quota
from ecom_twin.catchup import HEARTBEAT, CatchUp, claim, remember_chat
from ecom_twin.console import ConsoleApp
from ecom_twin.dispatcher import Dispatcher
from ecom_twin.feishu import LarkCliFeishu
from ecom_twin.memory import MemoryStore
from ecom_twin.models import TaskSource, TaskStatus
from ecom_twin.runtime import AgentRuntime, RunEvent
from ecom_twin.runtime.base import RunSpec
from ecom_twin.store import utcnow

NOW = datetime(2026, 12, 26, 4, 0, tzinfo=timezone.utc)      # 上海 12:00，周六
LIMIT = "You've hit your session limit · resets 8pm (Asia/Shanghai)"


# ---- 额度 ----
@pytest.mark.parametrize("text,expected", [
    (LIMIT, "2026-12-26T12:01"),
    ("You've hit your session limit · resets 3:45am (Asia/Shanghai)", "2026-12-26T19:46"),          # 今天已经过了，是明天
    ("You've hit your weekly limit · resets Mon 12:00am (Asia/Shanghai)", "2026-12-27T16:01"),
    ("You've hit your weekly limit · resets Dec 28 at 10am (Asia/Singapore)", "2026-12-28T02:01"),
    ("You've hit your weekly limit · resets Jan 2 at 10am (Asia/Shanghai)", "2027-01-02T02:01"),
    ("Claude AI usage limit reached|1798266000", "2026-12-26T06:21"),
    ("You've hit your usage limit. Upgrade to Pro or try again in 2 days 3 hours 5 minutes.", "2026-12-28T07:06"),
    ("You've hit your Opus limit", "2026-12-26T05:01"),                                                # 读不出时间：一小时后
    ("You've hit your weekly limit · resets Jan 30 at 10am (Asia/Shanghai)", "2026-12-26T05:01"),      # 远得不合理：不信
    ("You've hit your session limit · resets 99pm", "2026-12-26T05:01"),
])
def test_reads_when_the_quota_comes_back(text, expected):
    assert quota.resume_at(text, NOW).strftime("%Y-%m-%dT%H:%M") == expected


@pytest.mark.parametrize("text", ["", "connection reset at 8pm", "429 rate limit", "广告额度已用完，resets 8pm"])
def test_other_errors_are_not_quota(text):
    assert quota.resume_at(text, NOW) is None


def test_only_a_bare_notice_counts_as_quota_in_a_normal_reply():
    assert quota.is_notice(LIMIT) and not quota.is_notice("客服问的 You've hit your session limit 是额度提示")


class Script(AgentRuntime):
    """按顺序演：每轮一组事件，记下收到的提示词和续跑的会话。"""
    name = "claude_code"

    def __init__(self, rounds, seen):
        super().__init__("x")
        self.rounds, self.seen = rounds, seen

    def build_command(self, spec, resume_id=None):
        return []

    def parse_line(self, obj):
        return []

    def run(self, spec, resume_id=None):
        self.seen.append((spec.prompt, resume_id))
        yield RunEvent("session", {"session_id": "s1"})
        yield from self.rounds.pop(0)


def fail(message):
    return [RunEvent("error", {"message": message}), RunEvent("done", {"ok": False})]


def done(text="relevant: yes; reason: 做完; waiting: 无\n做完了"):
    return [RunEvent("done", {"ok": True, "result": text})]


def setup(env, tmp_path, rounds, fallback=False):
    seen = []
    env.app.settings.runtime.default = "claude_code"
    env.app.settings.runtime.fallback = "codex" if fallback else "claude_code"
    d = Dispatcher(env.app, MemoryStore(env.app.store, tmp_path / "m"), lambda key: Script(rounds, seen),
                   workroot=tmp_path / "ws", sleep=lambda _s: None)
    return d, seen


def test_quota_defers_and_resumes_the_same_session(env, tmp_path):
    d, seen = setup(env, tmp_path, [fail(LIMIT), done()])
    tid, store = env.task.id, env.app.store
    d.run_task(tid, "把标题改好", resume=False)
    task, q = store.get_task(tid), store.get_task_queue(tid)
    assert task.status == TaskStatus.QUEUED and "自动接着跑" in task.blocker
    assert q["state"] == "queued" and q["not_before"]
    assert store.claim_next_task() is None and not store.queue_due()                 # 没到点不领，也不空转
    assert "额度用完了" in env.feishu.sent[-1]["text"] and "不用重发" in env.feishu.sent[-1]["text"]
    store.defer_task(tid, utcnow() - timedelta(seconds=1))                           # 到点了
    store.kv_set("quota:claude_code", "")
    item = store.claim_next_task()
    payload = json.loads(open(item["prompt_path"], encoding="utf-8").read())
    assert payload["resume"] and payload["prompt"].startswith(d.QUOTA_NOTE) and "把标题改好" in payload["prompt"]
    d.run_task(tid, payload["prompt"], payload["resume"])
    assert seen[-1][1] == "s1" and store.get_task(tid).status == TaskStatus.CLOSED


def test_quota_notice_printed_as_a_reply_is_not_a_result(env, tmp_path):
    d, _ = setup(env, tmp_path, [done(LIMIT)])
    d.run_task(env.task.id, "x", resume=False)
    assert env.app.store.get_task(env.task.id).status == TaskStatus.QUEUED


def test_fallback_runs_first_and_known_exhausted_runtime_is_skipped(env, tmp_path):
    d, seen = setup(env, tmp_path, [fail(LIMIT), done(), done()], fallback=True)
    d.run_task(env.task.id, "一", resume=False)
    assert env.app.store.get_task(env.task.id).status == TaskStatus.CLOSED and len(seen) == 2
    d.run_task(env.task.id, "二", resume=False)
    assert len(seen) == 3                                                            # 没再去撞一次用完的那个


def test_message_arriving_while_waiting_joins_the_deferred_round(env, tmp_path):
    from ecom_twin.dispatcher import enqueue_prompt
    d, _ = setup(env, tmp_path, [fail(LIMIT)])
    d.run_task(env.task.id, "原来的活", resume=False)
    until = env.app.store.get_task_queue(env.task.id)["not_before"]
    enqueue_prompt(env.app, tmp_path / "ws", env.task.id, "再加一句", resume=True)
    q = env.app.store.get_task_queue(env.task.id)
    text = open(q["prompt_path"], encoding="utf-8").read()
    assert q["not_before"] == until and "原来的活" in text and "再加一句" in text


def test_gives_up_after_too_many_waits(env, tmp_path):
    d, _ = setup(env, tmp_path, [fail(LIMIT) for _ in range(quota.MAX_DEFERS + 1)])
    for _ in range(quota.MAX_DEFERS + 1):
        env.app.store.kv_set("quota:claude_code", "")
        d.run_task(env.task.id, "x", resume=False)
    assert env.app.store.get_task(env.task.id).status == TaskStatus.FAILED


# ---- 叫停 ----
class Sleeper(AgentRuntime):
    name = "sleeper"

    def build_command(self, spec, resume_id=None):
        return [sys.executable, "-c", "import time; print('{}', flush=True); time.sleep(60)"]

    def parse_line(self, obj):
        return []


def test_stop_kills_the_running_process(tmp_path):
    flag = threading.Event()
    threading.Timer(0.3, flag.set).start()
    started = time.monotonic()
    events = list(Sleeper().run(RunSpec("p", "s", tmp_path, should_stop=flag.is_set)))
    assert time.monotonic() - started < 10 and not events[-1].data["ok"]


def test_stopped_task_waits_for_the_owner_instead_of_failing(env, tmp_path):
    d, seen = setup(env, tmp_path, [], fallback=True)
    store, tid = env.app.store, env.task.id
    store.kv_set(HEARTBEAT, utcnow().isoformat())

    class Stopped(Script):
        def run(self, spec, resume_id=None):
            self.seen.append(1)
            assert not spec.should_stop()                       # 上一轮留下的标记已经清掉
            assert d.stop_task(tid) == "正在停"
            assert spec.should_stop()
            yield from fail("killed")
    d.runtime_factory = lambda key: Stopped([], seen)
    store.request_stop(tid)
    d.run_task(tid, "x", resume=False)
    task = store.get_task(tid)
    assert task.status == TaskStatus.WAITING and "叫停" in task.blocker
    assert len(seen) == 1 and not store.stop_requested(tid)     # 不重试、不换底座


def test_stop_queued_idle_and_executing(env, tmp_path):
    d, _ = setup(env, tmp_path, [])
    tid, app = env.task.id, env.app
    assert d.stop_task(tid) == "它现在没在跑"
    app.store.enqueue_merged(tid, tmp_path, "x", False)
    app.tasks.set_status(tid, TaskStatus.QUEUED)
    assert d.stop_task(tid) == "已停下" and app.store.get_task_queue(tid)["state"] == "cancelled"
    app.tasks.set_status(tid, TaskStatus.EXECUTING)
    assert "停不了" in d.stop_task(tid) and app.store.get_task(tid).status == TaskStatus.EXECUTING


def feishu_msg(mid, text, **kw):
    return {"message_id": mid, "sender_id": "ou_boss", "chat_type": "p2p", "chat_id": "oc_dm", "content": text, **kw}


def test_owner_says_stop_in_the_task_thread(env, tmp_path):
    d, seen = setup(env, tmp_path, [done()])
    env.app.store.link_report("om_report", env.task.id)
    env.app.store.kv_set(HEARTBEAT, utcnow().isoformat())
    env.app.store.begin_run(env.task.id, "x", False)
    receipt = d.handle_message(feishu_msg("m1", "停一下", parent_id="om_report"))
    assert "正在停" in receipt and env.app.store.stop_requested(env.task.id) and not seen
    d.handle_message(feishu_msg("m2", "先停下，毛利改成 30%", parent_id="om_report"))
    assert len(seen) == 1                                       # 带了别的要求：当补充交给分身


# ---- 补收 ----
def test_catches_up_once_and_in_order(env):
    handled, calls = [], []

    def handle(msg):
        if not claim(env.app.store, msg):
            return False
        handled.append(msg["message_id"])
        return True

    def fetch(chat, kind, start, end):
        calls.append((chat, kind, start))
        if chat == "oc_gone":
            raise RuntimeError("机器人已不在群里")
        return [feishu_msg("m3", "后", create_time=3), feishu_msg("m2", "前", create_time=2)]
    env.feishu.missed_messages = fetch
    env.app.settings.intake.listen_chats = ["oc_gone"]
    remember_chat(env.app.store, feishu_msg("m1", "hi"))
    remember_chat(env.app.store, feishu_msg("m1", "群消息", chat_type="group", chat_id="oc_group"))
    handle(feishu_msg("m2", "前", event_id="ev-2"))             # 长连接已经收过这条
    c = CatchUp(env.app, handle)
    assert c.run(NOW - timedelta(hours=1), NOW) == 1 and handled == ["m2", "m3"]
    assert [(chat, kind) for chat, kind, _ in calls] == [("oc_dm", "p2p"), ("oc_gone", "group")]
    assert calls[0][2] == int((NOW - timedelta(hours=1, minutes=10)).timestamp())
    assert not claim(env.app.store, feishu_msg("m3", "后", event_id="ev-3"))     # 补过以后长连接又推来一次
    assert c.run(NOW - timedelta(days=30), NOW) == 0 and calls[-1][2] == int((NOW - timedelta(days=3)).timestamp())


def test_first_start_does_not_replay_history(env):
    env.feishu.missed_messages = lambda *a: pytest.fail("不该拉历史")
    c = CatchUp(env.app, lambda m: True)
    assert c.last_alive() is None and c.run(c.last_alive()) == 0
    env.app.store.kv_set(HEARTBEAT, NOW.isoformat())
    assert c.last_alive() == NOW


def test_waking_from_sleep_triggers_catch_up(env):
    ran = []
    c = CatchUp(env.app, lambda m: True)
    c.run = lambda since, now=None: ran.append(since) or 0
    for offset in (0, 1, 2, 3600):
        c.after_gap(NOW + timedelta(seconds=offset))
    assert ran == [NOW + timedelta(seconds=2)]


def test_history_items_look_like_live_events():
    f = LarkCliFeishu()
    user = {"id": "ou_boss", "sender_type": "user"}
    pages = [{"items": [
        {"message_id": "a", "msg_type": "text", "sender": user, "create_time": "1000", "parent_id": "p",
         "body": {"content": '{"text":"@_user_1 查库存"}'}, "mentions": [{"key": "@_user_1", "name": "运营分身"}]},
        {"message_id": "b", "msg_type": "text", "sender": {"id": "cli", "sender_type": "app"}, "body": {"content": '{"text":"我发的"}'}},
        {"message_id": "c", "msg_type": "text", "sender": user, "deleted": True, "body": {"content": '{"text":"撤回"}'}},
    ], "has_more": True, "page_token": "t"}, {"items": [
        {"message_id": "d", "msg_type": "image", "sender": user, "create_time": "2000", "body": {"content": '{"image_key":"img"}'}}]}]
    f._api = lambda method, path, params=None, data=None: pages.pop(0)
    a, d = f.missed_messages("oc", "group", 0, 9)
    assert a["content"] == "@运营分身 查库存" and a["chat_type"] == "group" and a["parent_id"] == "p" and a["create_time"] == 1000
    assert d["image_keys"] == ["img"] and d["sender_id"] == "ou_boss"
