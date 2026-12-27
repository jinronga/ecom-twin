"""桌面小人：`ecom-twin pet` 在 macOS 桌面上放一扇透明的窗，里面是 web/pet.html（只支持 macOS）。

和控制台的关系：
- 页面用的就是控制台的接口（问分身 /api/chat、动静 /api/pet），这里只管窗口：站哪、拖动、鼠标穿透、菜单
- 自己在随机端口起一份控制台服务，只监听 127.0.0.1，所以不要求另外开着 `ecom-twin console`
- 任务仍由 `ecom-twin serve` 执行；它没在跑时小人会直接说出来

窗口铺满小人所在那块屏的可用区域，小人只在页面里挪。不能用一扇跟着小人走的小窗：对话框要留地方，
站在屏幕边上时窗口会有一大半在屏幕外，接了第二块屏的 macOS 会把这种窗口挪到隔壁屏去。
所以空白处的点击必须漏给下面的程序：页面把小人和对话框占的矩形报过来，这边定时看鼠标在不在里面，
不在就让整扇窗穿透。
"""
from __future__ import annotations

import json
import os
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .paths import DATA_DIR

FIGURE_W, FIGURE_H = 150, 180          # 小人占的大小，和 pet.html 里的 --fw / --fh 一致
PANEL_H = 420                          # 对话框连间隙最多占多高，和 pet.html 里的 --ph 一致
SNAP = 24                              # 离屏幕底边这么近就当站在底边上
MARGIN = 40                            # 默认位置离屏幕右边的距离

SPOT_FILE = DATA_DIR / "pet-spot.json"
FIGURE_FILE = DATA_DIR / "pet-figure"  # 自己换的形象，只存本机，不进仓库
MAX_FIGURE_BYTES = 5 * 1024 * 1024
MISSING_DEPS = "缺少桌面窗口组件，先运行：.venv/bin/python -m pip install -e '.[pet]'"


class PetError(Exception):
    pass


@dataclass(frozen=True)
class Rect:
    """屏幕坐标，原点在左下角（和 AppKit 一致）。"""
    x: float
    y: float
    w: float
    h: float


@dataclass(frozen=True)
class Placement:
    left: float                # 小人左上角在页面里的位置（原点在可用区域左上角）
    top: float
    side: str                  # 对话框往小人的哪一侧展开：left / right
    below: bool                # 上方放不下时，对话框从小人头顶往下排
    spot: tuple[float, float]  # 收进屏幕以后，小人脚下中点的屏幕坐标


def default_spot(area: Rect) -> tuple[float, float]:
    return area.x + area.w - FIGURE_W / 2 - MARGIN, area.y


def settle(spot: tuple[float, float], area: Rect) -> Placement:
    """把小人收进屏幕可用区域，再决定对话框往哪边放。"""
    x = min(area.x + area.w - FIGURE_W / 2, max(area.x + FIGURE_W / 2, spot[0]))
    y = min(area.y + area.h - FIGURE_H, max(area.y, spot[1]))
    if y - area.y < SNAP:
        y = area.y
    top = area.y + area.h - y - FIGURE_H
    return Placement(left=round(x - FIGURE_W / 2 - area.x), top=round(top),
                     side="left" if x > area.x + area.w / 2 else "right", below=top < PANEL_H, spot=(x, y))


def hits(rects: list[Any], x: float, y: float) -> bool:
    """鼠标（页面坐标，原点在左上角）是否落在页面报过来的某个矩形里。"""
    return any(left <= x < left + w and top <= y < top + h for left, top, w, h in rects)


def clean_rects(value: Any) -> list[tuple[float, float, float, float]]:
    """页面传来的矩形只收四个数字的，别的丢掉。"""
    out = []
    try:
        items = list(value)  # 从 WebKit 过来的是 NSArray，不是 list，不能按类型判断
    except TypeError:
        return []
    for item in items:
        try:
            left, top, w, h = (float(v) for v in item)
        except (TypeError, ValueError):
            continue
        out.append((left, top, w, h))
    return out


def load_spot(path: Path | None = None) -> tuple[float, float] | None:
    try:
        data = json.loads((path or SPOT_FILE).read_text(encoding="utf-8"))
        return float(data["x"]), float(data["y"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_spot(spot: tuple[float, float], path: Path | None = None) -> None:
    path = path or SPOT_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"x": spot[0], "y": spot[1]}), encoding="utf-8")
    except OSError:
        pass  # 记不住位置不影响使用，下次还从右下角出来


def image_type(data: bytes) -> str | None:
    """按文件头认图片格式；不收 SVG，它能带脚本。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def set_figure(source: str, target: Path | None = None) -> str:
    """换形象：传图片路径就复制一份，传 default 就换回自带的。"""
    target = target or FIGURE_FILE
    if source == "default":
        target.unlink(missing_ok=True)
        return "已换回自带的形象"
    path = Path(source).expanduser()
    try:
        data = path.read_bytes()
    except OSError as e:
        raise PetError(f"读不到图片：{path}（{e.strerror}）") from e
    if len(data) > MAX_FIGURE_BYTES:
        raise PetError("图片超过 5 MB，压缩后再换")
    if image_type(data) is None:
        raise PetError("只支持 PNG、JPG、GIF、WebP 图片，建议用透明背景的 PNG")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return "形象已换好，重新打开小人后生效"


def read_figure(path: Path | None = None) -> tuple[bytes, str] | None:
    try:
        data = (path or FIGURE_FILE).read_bytes()
    except OSError:
        return None
    kind = image_type(data)
    return (data, kind) if kind else None


def console_url(base: str, token: str, task_id: str = "") -> str:
    """浏览器里打开控制台的登录链接；# 后面的任务号在登录跳转后仍会保留。"""
    return f"{base}/?token={quote(token)}" + (f"#task={quote(task_id)}" if task_id else "")


def _only_one(path: Path):
    """同一份数据只放一个小人。"""
    from .locks import hold
    handle = hold(path)
    if handle is None:
        raise PetError("小人已经在桌面上了，看不到的话点菜单栏的盒子图标叫出来")
    return handle


def run_pet(store, memory, settings_path: Path | None = None, extra_menu: list | None = None) -> None:
    if sys.platform != "darwin":
        raise PetError("桌面小人目前只支持 macOS，其它系统请用 ecom-twin console")
    try:
        from .pet_window import show
    except ImportError as e:
        raise PetError(MISSING_DEPS) from e
    from .console import ConsoleApp, make_server
    lock = _only_one(DATA_DIR / "pet.lock")
    server, token = make_server(store, memory, port=0, token=os.environ.get("ECOM_TWIN_CONSOLE_TOKEN"),
                                settings_path=settings_path)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        show(f"http://127.0.0.1:{server.server_address[1]}", token, ConsoleApp(store, memory, settings_path).file_path,
             extra_menu or [])
    finally:
        server.shutdown()
        server.server_close()
        lock.close()
