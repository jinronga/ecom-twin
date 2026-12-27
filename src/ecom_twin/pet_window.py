"""桌面小人的窗口（AppKit + WKWebView）。只有 `ecom-twin pet` 会导入，需要 pyobjc（可选依赖 pet）。

能不碰 AppKit 就算清楚的（站哪、对话框放哪边、鼠标命中）都在 pet.py，这里只做接线。
"""
from __future__ import annotations

import json
import signal
import webbrowser
from pathlib import Path
from typing import Callable

import objc
from AppKit import (NSApplication, NSApplicationActivationPolicyAccessory,
                    NSApplicationDidChangeScreenParametersNotification, NSBackingStoreBuffered, NSColor, NSEvent,
                    NSFloatingWindowLevel, NSImage, NSMenu, NSMenuItem, NSOpenPanel, NSPanel, NSScreen, NSStatusBar,
                    NSVariableStatusItemLength, NSWindowCollectionBehaviorCanJoinAllSpaces, NSWorkspace,
                    NSWindowCollectionBehaviorFullScreenAuxiliary, NSWindowStyleMaskBorderless,
                    NSWindowStyleMaskNonactivatingPanel)
from Foundation import NSURL, NSMakeRect, NSNotificationCenter, NSObject, NSTimer, NSURLRequest
from PyObjCTools import AppHelper
from WebKit import WKWebsiteDataStore, WKWebView, WKWebViewConfiguration

from .pet import FIGURE_H, Rect, clean_rects, console_url, default_spot, hits, load_spot, save_spot, settle
from .voice import VoiceSession

POINTER_INTERVAL = 0.06  # 隔多久看一次鼠标在不在小人身上


class PetPanel(NSPanel):
    def canBecomeKeyWindow(self):  # noqa: N802 —— 无边框窗口默认不能输入文字
        return True


class PetWebView(WKWebView):
    def acceptsFirstMouse_(self, _event):  # noqa: N802 —— 正在用别的程序时，第一下点击就要算数
        return True


class PetController(NSObject):
    def initWithBase_token_(self, base, token):  # noqa: N802
        self = objc.super(PetController, self).init()
        if self is None:
            return None
        self.base, self.token = base, token
        self.rects, self.through, self.ready, self.extra_menu = [], True, False, []
        self.spot = load_spot() or default_spot(self._area(None))
        # 听写在别的线程里做，结果要回主线程才能交给页面
        self.voice = VoiceSession(lambda event: AppHelper.callAfter(self._call, "petVoice", event))
        self._build_window()
        self._build_status_item()
        NSNotificationCenter.defaultCenter().addObserver_selector_name_object_(
            self, "place:", NSApplicationDidChangeScreenParametersNotification, None)
        self.timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            POINTER_INTERVAL, self, "watchPointer:", None, True)
        return self

    # ---- 窗口 ----
    @objc.python_method
    def _build_window(self):
        area = self._area(self.spot)
        frame = NSMakeRect(area.x, area.y, area.w, area.h)
        style = NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel  # 点它不抢别的程序的焦点
        self.panel = PetPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            frame, style, NSBackingStoreBuffered, False)
        self.panel.setTitle_("电商分身")
        self.panel.setOpaque_(False)
        self.panel.setBackgroundColor_(NSColor.clearColor())
        self.panel.setHasShadow_(False)
        self.panel.setLevel_(NSFloatingWindowLevel)
        self.panel.setHidesOnDeactivate_(False)
        self.panel.setBecomesKeyOnlyIfNeeded_(True)
        self.panel.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces | NSWindowCollectionBehaviorFullScreenAuxiliary)
        self.panel.setIgnoresMouseEvents_(True)
        config = WKWebViewConfiguration.alloc().init()
        config.setWebsiteDataStore_(WKWebsiteDataStore.nonPersistentDataStore())  # 登录令牌不落盘
        config.userContentController().addScriptMessageHandler_name_(self, "pet")
        self.web = PetWebView.alloc().initWithFrame_configuration_(NSMakeRect(0, 0, area.w, area.h), config)
        self.web.setValue_forKey_(False, "drawsBackground")
        self.web.setNavigationDelegate_(self)
        self.web.setUIDelegate_(self)
        self.panel.setContentView_(self.web)
        url = f"{self.base}/pet?token={self.token}"
        self.web.loadRequest_(NSURLRequest.requestWithURL_(NSURL.URLWithString_(url)))

    @objc.python_method
    def _area(self, spot):
        """小人所在那块屏幕去掉菜单栏和程序坞后的区域；原来那块屏拔掉了就用主屏。"""
        screens = list(NSScreen.screens())
        chosen = screens[0]
        if spot:
            x, y = spot[0], spot[1] + FIGURE_H / 2
            for screen in screens:
                f = screen.frame()
                if f.origin.x <= x < f.origin.x + f.size.width and f.origin.y <= y < f.origin.y + f.size.height:
                    chosen = screen
        f = chosen.visibleFrame()
        return Rect(f.origin.x, f.origin.y, f.size.width, f.size.height)

    def place_(self, _sender):
        area = self._area(self.spot)
        p = settle(self.spot, area)
        frame = NSMakeRect(area.x, area.y, area.w, area.h)
        if self.panel.frame() != frame:  # 换了屏，或者程序坞、分辨率变了
            self.panel.setFrame_display_(frame, True)
        self._call("petPlace", {"left": p.left, "top": p.top, "side": p.side, "below": p.below})
        return p

    @objc.python_method
    def _call(self, name, value):
        if self.ready:
            self.web.evaluateJavaScript_completionHandler_(f"window.{name}({json.dumps(value)})", None)

    def watchPointer_(self, _timer):  # noqa: N802
        if not self.panel.isVisible():
            return
        if NSEvent.pressedMouseButtons() and not self.through:  # 正按着小人（拖动、选字）时不切换
            return
        mouse, f = NSEvent.mouseLocation(), self.panel.frame()
        through = not hits(self.rects, mouse.x - f.origin.x, f.origin.y + f.size.height - mouse.y)
        if through != self.through:
            self.through = through
            self.panel.setIgnoresMouseEvents_(through)

    # ---- 页面发来的动作 ----
    def userContentController_didReceiveScriptMessage_(self, _controller, message):  # noqa: N802
        body = message.body()
        kind = body.get("t")
        if kind == "ready":
            self.ready = True
            self.place_(None)
            self.panel.orderFrontRegardless()
        elif kind == "rects":
            self.rects = clean_rects(body.get("rects"))
        elif kind == "move":
            # 拖的时候记真实位置，摆的时候才收进屏幕；不分开记，贴边以后就拖不动了
            self.spot = (self.spot[0] + float(body.get("dx") or 0), self.spot[1] - float(body.get("dy") or 0))
            self.place_(None)
        elif kind == "drop":
            self.spot = self.place_(None).spot
            save_spot(self.spot)
        elif kind == "focus":
            self.panel.makeKeyWindow()
        elif kind in ("listen", "finish", "cancel", "download"):
            getattr(self.voice, kind)()
        elif kind == "file":
            self._open_file(str(body.get("id") or ""))
        elif kind == "menu":
            NSMenu.popUpContextMenu_withEvent_forView_(self._menu(), NSApplication.sharedApplication().currentEvent(),
                                                       self.web)
        elif kind == "open":
            webbrowser.open(console_url(self.base, self.token, str(body.get("task") or "")))

    @objc.python_method
    def _open_file(self, file_id):
        """用默认程序打开分身交出来的表格或文件。路径由控制台按编号核对，页面给不了任意路径。"""
        path = self.file_path(file_id)
        if path is None:
            self._call("petVoice", {"state": "error", "text": "文件不在了"})
        else:
            NSWorkspace.sharedWorkspace().openURL_(NSURL.fileURLWithPath_(str(path)))

    def webView_runOpenPanelWithParameters_initiatedByFrame_completionHandler_(self, _web, params, _frame, handler):  # noqa: N802
        panel = NSOpenPanel.openPanel()
        panel.setAllowsMultipleSelection_(bool(params.allowsMultipleSelection()))
        panel.setLevel_(self.panel.level() + 1)  # 小人永远在最前，选文件的窗口要盖得住它
        handler(panel.URLs() if panel.runModal() == 1 else None)

    def webView_decidePolicyForNavigationAction_decisionHandler_(self, _web, action, handler):  # noqa: N802
        """这扇窗只放小人那一页，别的地址一律不去。"""
        url = str(action.request().URL().absoluteString())
        handler(1 if url.split("?")[0] == f"{self.base}/pet" else 0)

    # ---- 菜单 ----
    @objc.python_method
    def _build_status_item(self):
        self.status = NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
        image = NSImage.imageWithSystemSymbolName_accessibilityDescription_("shippingbox.fill", "电商分身")
        if image is None:
            self.status.button().setTitle_("电商分身")
        else:
            self.status.button().setImage_(image)
        menu = NSMenu.alloc().init()
        menu.setDelegate_(self)
        self.status.setMenu_(menu)
        self._fill(menu)

    def menuNeedsUpdate_(self, menu):  # noqa: N802
        self._fill(menu)

    @objc.python_method
    def _menu(self):
        menu = NSMenu.alloc().init()
        self._fill(menu)
        return menu

    @objc.python_method
    def _fill(self, menu):
        menu.removeAllItems()
        for title, action in (("收起来" if self.panel.isVisible() else "叫出来", "toggle:"), ("打开控制台", "openConsole:"),
                              ("回到屏幕右下角", "goHome:"), (None, None),
                              *((title, i) for i, (title, _) in enumerate(self.extra_menu)),
                              *([(None, None)] if self.extra_menu else []), ("退出（任务照常跑）", "quit:")):
            if title is None:
                menu.addItem_(NSMenuItem.separatorItem())
                continue
            extra = isinstance(action, int)
            item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, "extra:" if extra else action, "")
            item.setTag_(action if extra else 0)
            item.setTarget_(self)
            menu.addItem_(item)

    def toggle_(self, _sender):
        if self.panel.isVisible():
            self.panel.orderOut_(None)
        else:
            self.place_(None)
            self.panel.orderFrontRegardless()

    def extra_(self, sender):
        self.extra_menu[sender.tag()][1]()

    def openConsole_(self, _sender):  # noqa: N802
        webbrowser.open(console_url(self.base, self.token))

    def goHome_(self, _sender):  # noqa: N802
        self.spot = default_spot(self._area(None))
        save_spot(self.spot)
        self.place_(None)
        self.panel.orderFrontRegardless()

    def quit_(self, _sender):
        AppHelper.stopEventLoop()


def show(base: str, token: str, file_path: Callable[[str], Path | None] = lambda _id: None,
         extra_menu: list[tuple[str, Callable[[], None]]] | None = None) -> None:
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)  # 不在程序坞里占位置
    controller = PetController.alloc().initWithBase_token_(base, token)
    controller.file_path, controller.extra_menu = file_path, extra_menu or []
    print("小人已经站到桌面上：点它说话，拖动换位置，右键打开菜单。Ctrl+C 退出。", flush=True)
    # AppHelper 自带的 Ctrl+C 处理只在应用对象由它创建时才装上，这里要自己接；看鼠标的定时器会让它及时执行
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: AppHelper.stopEventLoop())
    AppHelper.runEventLoop()
    del controller
