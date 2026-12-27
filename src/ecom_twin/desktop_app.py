"""装好的「电商分身.app」双击后跑的就是这里（命令行里是 `ecom-twin app`）。

给不用命令行的人：小人站上桌面，任务服务交给系统常驻，设置在菜单栏图标里打开。
- 没填过飞书：任务服务用本地模式跑，在小人里就能对话；填好以后自动换成连飞书的
- 退出 App 只是收起小人，任务服务照常跑；菜单里可以停
- 升级就是用新的 App 覆盖旧的，再打开一次：发现版本变了会让任务服务换上新代码
"""
from __future__ import annotations

import threading
import webbrowser
from pathlib import Path
from typing import Any

from . import __version__, service
from .paths import DATA_HOME, ensure_data_home

VERSION_FILE = DATA_HOME / "app-version"
CHECK_SECONDS = 5


def feishu_ready() -> bool:
    """飞书凭证和负责人都填了，才用连飞书的模式。"""
    from .config import load_settings
    from .setup_config import feishu_credentials
    try:
        return all(feishu_credentials()) and bool(load_settings(None).feishu.owner_open_id)
    except (OSError, ValueError, KeyError, TypeError):
        return False


class ServiceKeeper:
    """让常驻服务和现在的版本、模式对得上。只有这两样变了才重启，免得打断正在跑的任务。"""

    def __init__(self, svc: Any = service, version_file: Path = VERSION_FILE):
        self.svc, self.version_file = svc, version_file
        self.paused = False

    def _stamp(self) -> str:
        # 装在哪里也算：从旧位置换到「应用程序」以后，常驻服务要跟着换
        return f"{__version__}|{Path(__file__).stat().st_mtime_ns}|{Path(__file__)}|{'feishu' if feishu_ready() else 'local'}"

    def ensure(self) -> bool:
        """返回这次有没有启动或换新。"""
        if self.paused:
            return False
        stamp, last = self._stamp(), self.version_file.read_text(encoding="utf-8") if self.version_file.exists() else ""
        if stamp == last and self.svc.status().get("loaded"):
            return False
        self.reload(stamp)
        return True

    def reload(self, stamp: str | None = None) -> None:
        stamp = stamp or self._stamp()
        self.paused = False
        self.svc.reload(local=stamp.endswith("|local"))
        self.version_file.write_text(stamp, encoding="utf-8")

    def stop(self) -> None:
        """连系统里的常驻登记一起去掉：只停进程的话，删掉 App 以后每次登录系统还会去找它。要用时点「重启任务服务」。"""
        self.paused = True
        self.svc.uninstall()


def run_app() -> None:
    from .config import load_dotenv, load_settings
    from .memory import MemoryStore
    from .pet import run_pet
    from .setup_web import SetupApp, SetupServer
    from .store import Store

    ensure_data_home()
    load_dotenv()
    setup = SetupApp()
    server = SetupServer(("127.0.0.1", 0), setup)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    keeper = ServiceKeeper()
    done = threading.Event()

    def keep() -> None:
        while not done.is_set():
            try:
                keeper.ensure()
            except (OSError, RuntimeError) as e:
                print(f"任务服务没起来：{e}", flush=True)
            done.wait(CHECK_SECONDS)

    threading.Thread(target=keep, daemon=True).start()
    settings = load_settings(None)
    first_time = not VERSION_FILE.exists()
    if first_time:
        webbrowser.open(server.url)
    store = Store(settings.db_path)
    try:
        run_pet(store, MemoryStore(store, settings.memory_dir), extra_menu=[
            ("设置", lambda: webbrowser.open(server.url)),
            ("重启任务服务（改了设置后点）", lambda: threading.Thread(target=keeper.reload, daemon=True).start()),
            ("停掉任务服务", lambda: threading.Thread(target=keeper.stop, daemon=True).start()),
        ])
    finally:
        done.set()
        server.shutdown()
        setup.close()
