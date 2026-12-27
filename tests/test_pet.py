"""桌面小人：站位和换边、鼠标命中、换形象、动静接口、页面登录。窗口本身（AppKit）不在离线测试里。"""

import http.cookiejar
import threading
import urllib.error
import urllib.request

import pytest

import ecom_twin.pet as pet
from ecom_twin.console import ROLE_REVIEWER, allowed, make_server
from ecom_twin.memory import MemoryStore
from ecom_twin.models import Task, TaskSource, TaskStatus
from ecom_twin.pet import FIGURE_H, FIGURE_W, PetError, Rect, clean_rects, console_url, default_spot, hits, settle
from ecom_twin.store import Store

AREA = Rect(0, 66, 1920, 984)          # 主屏去掉菜单栏和程序坞
RIGHT = Rect(1920, -82, 1470, 924)     # 右边的第二块屏，底边比主屏低
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 16


@pytest.fixture
def server(tmp_path):
    store = Store(":memory:")
    srv, token = make_server(store, MemoryStore(store, tmp_path), port=0, token="tok-pet")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield store, f"http://127.0.0.1:{srv.server_address[1]}", token, srv
    srv.shutdown()
    srv.server_close()


def test_default_spot_stands_at_bottom_right():
    p = settle(default_spot(AREA), AREA)
    assert p.top == AREA.h - FIGURE_H and p.left + FIGURE_W < AREA.w
    assert p.side == "left" and not p.below


@pytest.mark.parametrize("area", [AREA, RIGHT])
@pytest.mark.parametrize("spot", [(-9999, -9999), (9999, 9999), (-9999, 9999), (9999, -9999)])
def test_figure_never_leaves_the_screen(area, spot):
    p = settle(spot, area)
    assert 0 <= p.left <= area.w - FIGURE_W and 0 <= p.top <= area.h - FIGURE_H


def test_panel_opens_towards_the_roomy_side():
    assert settle((200, 66), AREA).side == "right"
    assert settle((1700, 66), AREA).side == "left"
    assert settle((200, 1000), AREA).below and not settle((200, 66), AREA).below
    # 上方刚好放得下对话框时仍往上放
    assert not settle((200, AREA.y + AREA.h - FIGURE_H - pet.PANEL_H), AREA).below


def test_snaps_to_floor_only_when_close():
    assert settle((500, AREA.y + 10), AREA).spot[1] == AREA.y
    assert settle((500, AREA.y + 60), AREA).spot[1] == AREA.y + 60


def test_clicks_outside_reported_rects_pass_through():
    rects = clean_rects([(10, 20, 100, 50), (1, 2, 3), "坏的", None, ("a", 1, 2, 3)])
    assert rects == [(10, 20, 100, 50)]
    assert hits(rects, 10, 20) and hits(rects, 109, 69)
    assert not hits(rects, 110, 30) and not hits(rects, 50, 70) and not hits([], 0, 0)
    assert clean_rects(None) == []


def test_rects_from_webkit_are_not_python_lists():
    class Bridged:  # NSArray 过桥后能遍历，但不是 list
        def __init__(self, *items):
            self.items = items

        def __iter__(self):
            return iter(self.items)
    assert clean_rects(Bridged(Bridged(1, 2, 3, 4))) == [(1, 2, 3, 4)]


def test_spot_is_remembered_and_broken_file_is_ignored(tmp_path):
    path = tmp_path / "data" / "spot.json"
    assert pet.load_spot(path) is None
    pet.save_spot((12.5, 66), path)
    assert pet.load_spot(path) == (12.5, 66)
    path.write_text("{", encoding="utf-8")
    assert pet.load_spot(path) is None


def test_change_figure_and_reset(tmp_path):
    source, target = tmp_path / "me.png", tmp_path / "data" / "figure"
    source.write_bytes(PNG)
    pet.set_figure(str(source), target)
    assert pet.read_figure(target) == (PNG, "image/png")
    pet.set_figure("default", target)
    assert pet.read_figure(target) is None
    pet.set_figure("default", target)  # 本来就是自带的，再换回一次也不报错


def test_figure_rejects_non_images(tmp_path):
    target = tmp_path / "figure"
    svg = tmp_path / "x.svg"
    svg.write_text("<svg xmlns='http://www.w3.org/2000/svg'><script/></svg>", encoding="utf-8")
    big = tmp_path / "big.png"
    big.write_bytes(PNG + b"0" * pet.MAX_FIGURE_BYTES)
    for source in (svg, big, tmp_path / "none.png"):
        with pytest.raises(PetError):
            pet.set_figure(str(source), target)
    assert not target.exists()


def test_pet_api_lists_task_news_without_chats(server):
    store, base, token, _ = server
    store.save_task(Task("T-1", "保温杯上架", TaskSource.SELF_DM, "上品", status=TaskStatus.AWAITING_APPROVAL))
    store.save_task(Task("T-2", "查库存", TaskSource.SELF_DM, "待定", status=TaskStatus.RUNNING))
    store.save_task(Task("T-3", "聊天", TaskSource.CHAT, "待定", status=TaskStatus.RUNNING))
    store.save_task(Task("T-4", "调价", TaskSource.MESSAGE, "改价", status=TaskStatus.WAITING, blocker="问" * 200))
    from ecom_twin.console import ConsoleApp
    d = ConsoleApp(store, None).pet_view()
    assert {t["id"] for t in d["tasks"]} == {"T-1", "T-2", "T-4"}
    assert d["busy"] == 2 and d["serve_alive"] is False          # 对话也算在忙
    assert len(next(t for t in d["tasks"] if t["id"] == "T-4")["note"]) == 80


def test_pet_page_needs_login_and_keeps_its_path(server, tmp_path, monkeypatch):
    _, base, token, srv = server
    for path in ("/pet", "/pet-figure", "/api/pet"):
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(base + path)
        assert e.value.code in (401, 404)
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    with opener.open(f"{base}/pet?token={token}") as r:
        assert r.url == base + "/pet" and "petPlace" in r.read().decode()
    monkeypatch.setattr(pet, "FIGURE_FILE", tmp_path / "figure")
    with pytest.raises(urllib.error.HTTPError) as e:
        opener.open(base + "/pet-figure")
    assert e.value.code == 404
    (tmp_path / "figure").write_bytes(PNG)
    with opener.open(base + "/pet-figure") as r:
        assert r.headers["Content-Type"] == "image/png" and r.read() == PNG
    with opener.open(f"{base}/?token={token}") as r:              # 控制台原来的登录不受影响
        assert r.url == base + "/" and "petPlace" not in r.read().decode()


def test_reviewer_can_only_look():
    assert allowed(ROLE_REVIEWER, "GET", "/api/pet") and not allowed(ROLE_REVIEWER, "POST", "/api/chat")


def test_console_link_carries_the_task():
    assert console_url("http://127.0.0.1:1", "a/b") == "http://127.0.0.1:1/?token=a/b"
    assert console_url("http://127.0.0.1:1", "t&x", "T 1#") == "http://127.0.0.1:1/?token=t%26x#task=T%201%23"


def test_second_pet_is_refused(tmp_path):
    lock = pet._only_one(tmp_path / "pet.lock")
    with pytest.raises(PetError):
        pet._only_one(tmp_path / "pet.lock")
    lock.close()
    pet._only_one(tmp_path / "pet.lock").close()


def test_other_systems_get_a_clear_message(monkeypatch):
    monkeypatch.setattr(pet.sys, "platform", "linux")
    with pytest.raises(PetError, match="macOS"):
        pet.run_pet(None, None)
