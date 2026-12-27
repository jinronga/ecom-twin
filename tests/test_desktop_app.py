"""安装包：常驻服务跟着版本和模式换新、打包只带 Git 里的文件。不真的打包，也不碰真实的 LaunchAgents。"""

import importlib.util
import plistlib
from pathlib import Path

from ecom_twin import desktop_app, service
from ecom_twin.desktop_app import ServiceKeeper

from test_service import FakeLaunchctl

ROOT = Path(__file__).resolve().parents[1]


class FakeService:
    def __init__(self):
        self.loaded, self.calls = False, []

    def status(self):
        return {"loaded": self.loaded}

    def reload(self, local):
        self.loaded = True
        self.calls.append("local" if local else "feishu")

    def uninstall(self):
        self.loaded = False


def test_service_is_replaced_only_when_something_changed(tmp_path, monkeypatch):
    ready = {"feishu": False}
    monkeypatch.setattr(desktop_app, "feishu_ready", lambda: ready["feishu"])
    svc = FakeService()
    keeper = ServiceKeeper(svc, tmp_path / "v")
    assert keeper.ensure() and not keeper.ensure() and svc.calls == ["local"]        # 第一次：本地模式
    ready["feishu"] = True
    assert keeper.ensure() and svc.calls == ["local", "feishu"]                       # 填好飞书：自动换过去
    monkeypatch.setattr(desktop_app, "__version__", "9.9")
    assert ServiceKeeper(svc, tmp_path / "v").ensure() and len(svc.calls) == 3        # 装了新版
    svc.loaded = False
    assert keeper.ensure()                                                            # 被卸掉了：装回来
    keeper.stop()
    assert not keeper.ensure() and not svc.loaded                                     # 自己停的不拉起来
    keeper.reload()
    assert svc.loaded and not keeper.ensure()


def test_feishu_mode_needs_both_credentials_and_owner(monkeypatch, tmp_path):
    import ecom_twin.config as config
    import ecom_twin.setup_config as setup_config
    monkeypatch.setattr(setup_config, "feishu_credentials", lambda: ("id", "secret"))
    s = config.Settings(db_path=tmp_path / "x.db")
    monkeypatch.setattr(config, "load_settings", lambda _p: s)
    assert not desktop_app.feishu_ready()
    s.feishu.owner_open_id = "ou_me"
    assert desktop_app.feishu_ready()


def test_reload_unloads_the_old_definition_first(tmp_path):
    ctl, plist = FakeLaunchctl(loaded=True), tmp_path / "x.plist"
    service.reload(run=ctl, plist=plist, local=True)
    assert ctl.calls.index("bootout") < ctl.calls.index("bootstrap") and ctl.loaded
    assert plistlib.loads(plist.read_bytes())["ProgramArguments"][-2:] == ["serve", "--local"]


def test_local_pages_never_wait_for_a_name_lookup(monkeypatch):
    import socket
    from http.server import BaseHTTPRequestHandler
    from ecom_twin.local_http import LocalServer
    monkeypatch.setattr(socket, "getfqdn", lambda *a: (_ for _ in ()).throw(AssertionError("不该反查域名")))
    server = LocalServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    assert server.server_port == server.server_address[1]
    server.server_close()


def load_build_app():
    spec = importlib.util.spec_from_file_location("build_app", ROOT / "packaging" / "build_app.py")
    build_app = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build_app)
    return build_app


def test_unpacked_zip_can_be_packaged_too(tmp_path, monkeypatch):
    build_app = load_build_app()
    for name in ("src/a.py", "src/__pycache__/a.pyc", "src/x.egg-info/PKG", "memory/README.md", "memory/.history/old.md", "config/compliance.toml",
                 "config/settings.toml"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x", encoding="utf-8")
    monkeypatch.setattr(build_app, "ROOT", tmp_path)
    assert not build_app.in_git()
    assert build_app.tracked("src", "memory", "config/compliance.toml") == ["config/compliance.toml", "memory/README.md", "src/a.py"]


def test_package_only_ships_needed_files():
    build_app = load_build_app()
    shipped = build_app.tracked(*build_app.RESOURCES, "src")
    assert "config/settings.example.toml" in shipped and "src/ecom_twin/web/pet.html" in shipped
    assert not [f for f in shipped if f.endswith((".env", "settings.toml", ".db")) or f.startswith("data/")]
