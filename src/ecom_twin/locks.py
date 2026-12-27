"""跨进程的「只能有一个」锁：同一份数据只能有一个任务服务、一个桌面小人。"""
from __future__ import annotations

import fcntl
from pathlib import Path


def hold(path: Path):
    """拿到就返回文件对象，要一直留着；进程退出（包括崩溃）系统自动放开。别人拿着时返回 None。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a", encoding="utf-8")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle
