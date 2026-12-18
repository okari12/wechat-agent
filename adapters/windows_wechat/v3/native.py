"""Win32 boundary. Only an explicit invocation connects the installed desktop SDK."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import sys

from wechat_agent.v3.contracts import Rejected
from .capture import BoundPreview, Capture
from .desktop import Desktop
from .inbound import check_account

MUTEX = "Global\\WechatResonanceAdapter"


@contextmanager
def exclusive(name=MUTEX):
    if sys.platform != "win32":
        raise Rejected("windows_required")
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    ctypes.set_last_error(0)
    handle = kernel.CreateMutexW(None, False, name)
    if not handle:
        raise Rejected("mutex_unavailable")
    try:
        if ctypes.get_last_error() == 183:
            raise Rejected("adapter_active")
        yield
    finally:
        kernel.CloseHandle(handle)


def _desktop(chat, scope, title):
    import win32gui
    from wechatauto import rhythm
    from wechatauto.guia import WeChatGUI

    def active(hwnd):
        return bool(hwnd and win32gui.GetForegroundWindow() == hwnd
                    and win32gui.IsWindowEnabled(hwnd) and not win32gui.IsIconic(hwnd))

    return Desktop(chat, WeChatGUI(), scope, title, active=active, gate=lambda: rhythm.gate("send"))


@contextmanager
def _reader(scope):
    from wechatauto import WeChatDB

    chat = WeChatDB()
    try:
        check_account(chat, scope)
        yield chat
    finally:
        close = getattr(chat, "close", None)
        if callable(close):
            close()


@contextmanager
def connect(scope, title, *, want_ui):
    with exclusive(), _reader(scope) as chat:
        yield chat, _desktop(chat, scope, title) if want_ui else None


def export_factory(mode, title):
    if mode == "off":
        return None
    if mode not in ("files", "preview"):
        raise Rejected("invalid_media_mode")

    @contextmanager
    def factory(device, stop):
        def alias(key):
            match = device.db.execute("SELECT source FROM wx_seen WHERE b=? AND alias=?",
                                      (device.binding, key)).fetchone()
            return match[0] if match else key

        scope, root = device.scope, device.path.parent / "preview"
        with _reader(scope) as chat:
            if mode == "files":
                yield Capture(chat, scope, root, alias=alias)
                return
            import uiautomation as auto
            from wechatauto import MediaDownloader
            from ..managed import RecordViewer

            with auto.UIAutomationInitializerInThread():
                desktop = _desktop(chat, scope, title)

                def viewer(anchors):
                    if stop.is_set() or not desktop.ready():
                        return None
                    # Only the SDK's static window, button and save-dialog helpers are used.
                    return RecordViewer(BoundPreview(desktop.gui, title), MediaDownloader, title, True, stop,
                                        anchors=anchors, timeout=12)

                yield Capture(chat, scope, root, viewer=viewer, alias=alias)

    factory.needs_ui = mode == "preview"
    return factory
