"""Win32 boundary. Only an explicit invocation connects the installed desktop SDK."""
from __future__ import annotations

import ctypes
import os
import sys
from contextlib import ExitStack, contextmanager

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


def create_desktop(chat, scope, title):
    import win32gui
    from wechatauto import rhythm
    from wechatauto.guia import WeChatGUI

    from .controls import NativeControls

    def active(hwnd):
        return bool(hwnd and win32gui.GetForegroundWindow() == hwnd
                    and win32gui.IsWindowEnabled(hwnd) and not win32gui.IsIconic(hwnd))

    desktop = Desktop(chat, WeChatGUI(), scope, title, active=active, gate=lambda: rhythm.gate("send"),
                      controls=NativeControls())
    desktop.address_enabled = os.environ.get("WECHAT_V3_NATIVE_ADDRESSING") == "1"
    return desktop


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
        yield chat, create_desktop(chat, scope, title) if want_ui else None


def export_factory(mode, title):
    if mode == "off":
        return None
    if mode not in ("files", "preview"):
        raise Rejected("invalid_media_mode")

    @contextmanager
    def factory(device, stop):
        from .inbound import origin

        def verify(source, row):
            return origin(device, source, row)

        def alias(key):
            match = device.db.execute("SELECT source FROM wx_seen WHERE b=? AND alias=?",
                                      (device.binding, key)).fetchone()
            return match[0] if match else key

        scope, root = device.scope, device.path.parent / "preview"
        with _reader(scope) as chat:
            if mode == "files":
                yield Capture(chat, scope, root, alias=alias, verify=verify)
                return
            import uiautomation as auto
            from wechatauto import MediaDownloader

            from .preview import RecordViewer, preview_windows

            with auto.UIAutomationInitializerInThread(), ExitStack() as previews:
                desktop = create_desktop(chat, scope, title)

                def viewer(anchors):
                    if stop.is_set() or not desktop.ready():
                        return None
                    # Only the SDK's static window, button and save-dialog helpers are used.
                    view = RecordViewer(BoundPreview(desktop.gui, title), MediaDownloader, title, True, stop,
                                        anchors=anchors, timeout=26)
                    view.protected = previews.enter_context(preview_windows(desktop.gui, images=True))
                    return view

                def download(source, row, full, verified):
                    from . import documents
                    return documents.download(desktop, stop, source, row, full, verified)

                yield Capture(chat, scope, root, viewer=viewer, alias=alias, verify=verify, download=download)

    factory.needs_ui = mode == "preview"
    if factory.needs_ui:
        def fetch_clip(chat, scope, stop, row, full):
            import uiautomation as auto

            from . import clips

            with auto.UIAutomationInitializerInThread():
                return clips.download(create_desktop(chat, scope, title), stop, row, full)

        factory.local = export_factory("files", title)
        factory.fetch_clip = fetch_clip
    return factory


@contextmanager
def voice_factory(device, stop):
    from wechatauto import MediaDownloader

    from .speech import VoiceExport

    def alias(key):
        row = device.db.execute("SELECT source FROM wx_seen WHERE b=? AND alias=?", (device.binding, key)).fetchone()
        return row[0] if row else key

    with _reader(device.scope) as chat:
        def download(*args, **kwargs):
            if not stop.is_set():
                return MediaDownloader(chat, save_dir=kwargs["save_dir"]).download_voice(*args, **kwargs)
        yield VoiceExport(chat, device.scope, download, alias=alias)


def _cable_ready():
    """Read endpoint capabilities only. Opening a microphone requires an actual approved submit."""
    try:
        import numpy  # noqa: F401
        import pythoncom
        import sounddevice as sd
        from pycaw.pycaw import AudioUtilities
        pythoncom.CoInitialize()
        try:
            inputs = AudioUtilities.GetAllDevices(data_flow=1, device_state=1)
            return (sum(d.FriendlyName == "CABLE Output (VB-Audio Virtual Cable)" for d in inputs) == 1
                    and sum(d["name"] == "CABLE Input (VB-Audio Virtual Cable)"
                            and sd.query_hostapis(d["hostapi"])["name"] == "Windows WASAPI"
                            for d in sd.query_devices()) == 1)
        finally:
            pythoncom.CoUninitialize()
    except Exception:  # noqa: BLE001 - unavailable native audio endpoint
        return False


def _send_voice(ui, title, clip):
    from ..voice import VoiceChat, send_clips
    recording = VoiceChat(ui, title)
    send_clips(recording, [clip])
    return recording.submitted


def enable_voice(desktop, root, *, enabled=True, send=_send_voice, probe=_cable_ready):
    """A crash while recording must not be forgotten when a fresh desktop is opened."""
    import os

    from ..voice import RecordingUnresolved

    marker = root / "v3-recording-open"
    desktop.play_voice = None
    if marker.exists() or marker.is_symlink():
        desktop.recording_unresolved = True
        return
    if not enabled or not probe():
        return

    def play(ui, title, clip):
        try:
            with marker.open("xb") as f:
                f.write(b"pending\n")
                f.flush()
                os.fsync(f.fileno())
        except OSError:
            raise RecordingUnresolved() from None
        try:
            result = send(ui, title, clip)
        except RecordingUnresolved:
            raise
        except Exception:  # noqa: BLE001 - ambiguous native submission
            # The native primitive completed its recorder cleanup. Submission is still unknown.
            result = None
        try:
            marker.unlink()
        except OSError:
            raise RecordingUnresolved() from None
        return result

    desktop.play_voice = play
