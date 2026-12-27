"""补收离线期间的飞书消息：关机、合盖、服务停着的时候发来的，长连接收不到，启动或醒来后主动拉一遍。

- 从最后一次心跳往前多看 10 分钟开始拉，最多往前 3 天
- 拉哪些会话：和分身私聊过的人（负责人、审批人）、配置里监听的群。从没说过话的私聊不知道会话号，拉不到
- 每个会话记着「从哪个时间起还没补完」，拉失败、中途退出都从那里接着补，补完才清掉
- 拉回来的消息转成和长连接一样的格式，走同一个入口；按 message_id 去重，长连接收过的不会再处理一遍
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta
from typing import Any, Callable

from .store import utcnow

OVERLAP = timedelta(minutes=10)
MAX_LOOKBACK = timedelta(days=3)
GAP = timedelta(minutes=2)            # 心跳断了这么久，就当刚才合盖或停过
RETRY = timedelta(minutes=5)          # 有会话没补完，隔这么久再试
P2P_CHATS = "feishu:p2p_chats"
PENDING = "feishu:catchup_pending"
HEARTBEAT = "serve:heartbeat"


def claim(store: Any, msg: dict[str, Any]) -> bool:
    """这条消息是不是第一次见到。event_id 只有长连接有，补收的只有 message_id，两个都要没见过。
    升级前只登记过 event_id，所以消息记录里有的也算见过。"""
    mid = msg.get("message_id", "")
    fresh = store.mark_event_seen(msg.get("event_id") or mid)
    if mid:
        fresh = store.mark_event_seen(f"msg:{mid}") and fresh and not store.inbound_logged(mid)
    return fresh


def _load(store: Any, key: str, default: Any) -> Any:
    try:
        return json.loads(store.kv_get(key) or "null") or default
    except ValueError:
        return default


def remember_chat(store: Any, msg: dict[str, Any]) -> None:
    chat = msg.get("chat_id")
    if msg.get("chat_type") != "p2p" or not chat:
        return
    known = _p2p_chats(store)
    if chat not in known or not store.kv_get(P2P_CHATS):
        store.kv_set(P2P_CHATS, json.dumps(sorted({*known, chat})))


def _p2p_chats(store: Any) -> list[str]:
    # 升级前没记过：从以前的任务里找
    return _load(store, P2P_CHATS, None) or sorted(
        {t.origin_chat_id for t in store.list_tasks() if t.origin_chat_type == "p2p" and t.origin_chat_id})


class CatchUp:
    def __init__(self, app: Any, handle: Callable[[dict[str, Any]], Any]):
        self.app, self.handle = app, handle
        self._lock = threading.Lock()
        self._beat: datetime | None = None
        self._tried: datetime | None = None

    def last_alive(self) -> datetime | None:
        try:
            return datetime.fromisoformat(self.app.store.kv_get(HEARTBEAT) or "")
        except ValueError:
            return None

    def after_gap(self, now: datetime | None = None) -> int:
        """每秒叫一次。两次之间隔了很久，说明电脑刚睡醒，补一遍；上次有会话没补完的，隔几分钟再试。"""
        now = now or utcnow()
        before, self._beat = self._beat, now
        if before and now - before > GAP:
            return self.run(before, now)
        if self._tried and now - self._tried > RETRY and _load(self.app.store, PENDING, {}):
            return self.run(None, now)
        return 0

    def run(self, since: datetime | None, now: datetime | None = None) -> int:
        """补收 since 以来的消息，返回处理了几条。since 为空时只接着补上次没补完的；
        第一次启动没有心跳，就什么都不补，免得把历史消息当成新活。"""
        now = now or utcnow()
        fetch = getattr(self.app.feishu, "missed_messages", None)
        if not callable(fetch) or not self._lock.acquire(blocking=False):
            return 0
        try:
            store, self._tried, oldest = self.app.store, now, now - MAX_LOOKBACK
            pending: dict[str, list[str]] = _load(store, PENDING, {})
            if since is not None:
                chats = [(c, "p2p") for c in _p2p_chats(store)] + [(c, "group") for c in self.app.settings.intake.listen_chats]
                for chat_id, chat_type in chats:
                    start = min([since - OVERLAP] + ([datetime.fromisoformat(pending[chat_id][1])] if chat_id in pending else []))
                    pending[chat_id] = [chat_type, start.isoformat()]
            store.kv_set(PENDING, json.dumps(pending))  # 先记下要补哪些，中途退出下次接着补
            missed: list[dict[str, Any]] = []
            for chat_id, (chat_type, start) in list(pending.items()):
                begin = max(datetime.fromisoformat(start), oldest)
                try:
                    missed += fetch(chat_id, chat_type, int(begin.timestamp()), int(now.timestamp()) + 1)
                    del pending[chat_id]
                except Exception as e:  # noqa: BLE001 —— 一个会话拉不到（没权限、断网）不影响其它会话，留着下次再试
                    store.audit("message", chat_id, "catchup_failed", "system", {"error": str(e)[:300], "since": start})
                    if datetime.fromisoformat(start) < oldest:
                        del pending[chat_id]  # 一直失败到超过三天，不再试
            handled = 0
            for msg in sorted(missed, key=lambda m: m.get("create_time", 0)):
                handled += bool(self.handle(msg))
            store.kv_set(PENDING, json.dumps(pending))  # 拉到的都处理完了才算补完
            if handled:
                store.audit("message", "catchup", "caught_up", "system", {"count": handled})
            return handled
        finally:
            self._lock.release()
