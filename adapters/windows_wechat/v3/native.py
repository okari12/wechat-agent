"""Win32 boundary. Only an explicit invocation connects the installed desktop SDK."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import sys

from wechat_agent.v3.contracts import Rejected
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


@contextmanager
def connect(scope, title, *, want_ui):
    with exclusive():
        from wechatauto import WeChatDB

        chat = WeChatDB()
        try:
            check_account(chat, scope)
            desktop = None
            if want_ui:
                import win32gui
                from wechatauto import rhythm
                from wechatauto.guia import WeChatGUI

                def active(hwnd):
                    return bool(hwnd and win32gui.GetForegroundWindow() == hwnd
                                and win32gui.IsWindowEnabled(hwnd) and not win32gui.IsIconic(hwnd))

                desktop = Desktop(chat, WeChatGUI(), scope, title, active=active, gate=lambda: rhythm.gate("send"))
            yield chat, desktop
        finally:
            close = getattr(chat, "close", None)
            if callable(close):
                close()
