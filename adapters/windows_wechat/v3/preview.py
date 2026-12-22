"""WeChat 4.x export differences, sharing the scoped row resolver and viewport traversal."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import time
from contextlib import contextmanager, suppress
from pathlib import Path

from .. import managed
from ..managed import _redirect


@contextmanager
def video_preview(gui):
    """Close only a newly-created WeChat player. Cancellation must not skip cleanup."""
    import uiautomation as auto
    import win32con
    import win32gui
    import win32process

    main, pid = gui.main_hwnd, gui.pid

    def owned(hwnd):
        return bool(hwnd and win32gui.IsWindow(hwnd) and win32process.GetWindowThreadProcessId(hwnd)[1] == pid)

    def windows():
        handles = set()
        win32gui.EnumWindows(lambda hwnd, _: handles.add(hwnd), None)
        return handles

    def player(hwnd):
        if hwnd in (main, gui.main_hwnd) or not owned(hwnd) or not win32gui.IsWindowVisible(hwnd):
            return False
        control = auto.ControlFromHandle(hwnd)
        role = control.ClassName or ""
        return (role in {"mmui::PreviewWindow", "mmui::VideoPlayerWindow", "mmui::VideoPreviewWindow"}
                or role.startswith("Qt") and (control.Name or "").strip() == "图片和视频")

    if not owned(main):
        raise OSError("unbound_window")
    before = windows()
    try:
        yield
    finally:
        # A disappearing player must never redirect a close to the foreground.
        with suppress(Exception):
            players = [h for h in windows() - before if player(h)]
            if len(players) == 1 and owned(main) and player(players[0]):
                win32gui.PostMessage(players[0], win32con.WM_CLOSE, 0, 0)


class PhotoSource(managed.PhotoSource):
    def accepts_size(self, size):
        if not self.export_id or not self.thumbnail or len(self.checks) != 1:
            return False
        return abs(size - self.checks[0][0]) * 100 <= self.checks[0][0] * 4

    def check_jpeg(self, data):
        if self.checks and len(data) == self.checks[0][0] and data[-26:-24] != b"\xff\xd9":
            return False
        return super().check_jpeg(data)

    def matches(self, path, *, receipt=None):
        return super().matches(path, receipt=receipt) and (not receipt or self.check_jpeg(path.read_bytes()))


class PictureSave(managed.PictureSave):
    _dialog_message = re.compile(
        r"微信图片_(?P<message>\d{14}_[1-9]\d{0,18})_\d{1,10}(?:\.(?:jpe?g|png|webp|gif|bmp))?",
        re.IGNORECASE,
    )

    def collect(self, target, checks, *, photo=None):
        if self.before is None or not checks or target.exists() or target.is_symlink():
            return False
        now = self._names()
        if now is None:
            return False
        self.new.update(now - self.before)
        # Never pick an existing file or choose between candidates by searching for a digest.
        if len(self.new) != 1:
            return False
        name, = self.new
        path = self.directory / name
        try:
            info = path.lstat()
            match = self._name.fullmatch(name)
            message = match["message"]
            if message:
                if not photo or message != photo.export_id or checks != photo.checks:
                    return False
            else:
                created = time.mktime(time.strptime(match["saved"], "%Y-%m-%d_%H%M%S"))
                if not self.started - 12 <= created <= time.time() + 1:
                    return False
            born = getattr(info, "st_birthtime", info.st_ctime)
            if (not stat.S_ISREG(info.st_mode) or _redirect(info) or info.st_nlink != 1
                    or not 0 < info.st_size <= 24 << 20 or not self.started - .25 <= born <= time.time() + 1):
                return False
            exact_size = info.st_size in {size for size, _ in checks}
            if not exact_size and not (message and photo.accepts_size(info.st_size)):
                return False
            with path.open("rb") as stream:
                if not os.path.samestat(info, os.fstat(stream.fileno())):
                    return False
                data = stream.read(info.st_size + 1)
            if len(data) != info.st_size:
                return False
            receipt = None
            if exact_size and (len(data), hashlib.md5(data, usedforsecurity=False).hexdigest()) in checks:
                pass
            elif message and path.suffix.lower() in (".jpg", ".jpeg") and photo.check_jpeg(data):
                receipt = (message, hashlib.sha256(data).digest())
            else:
                return False
            current = path.lstat()
            if (not os.path.samestat(info, current) or current.st_mtime_ns != info.st_mtime_ns
                    or current.st_nlink != 1 or current.st_size != info.st_size
                    or _redirect(current) or self._names() != now or target.exists() or target.is_symlink()):
                return False
            # Move only the new, verified WeChat export. The encrypted source stays put.
            path.rename(target)
            self.receipt = receipt
            return True
        except (OSError, OverflowError, ValueError):
            return False


class RecordViewer(managed.RecordViewer):
    stale_preview = False
    retry_raised = False

    def _image(self, hwnd, row, folder):
        self.retry_raised = self.stale_preview = False
        rect = row.BoundingRectangle
        position = (rect.left, rect.top, rect.right, rect.bottom)
        path = super()._image(hwnd, row, folder)
        if path or not self.retry_raised or self.deadline - time.monotonic() <= 4:
            return path
        if self.stop.wait(.6) or not self._owns(hwnd) or not self._is_image(row):
            return None
        rect = row.BoundingRectangle
        if position != (rect.left, rect.top, rect.right, rect.bottom):
            return None
        if hwnd == self.gui.main_hwnd and self.ui.current_chat() != self.title:
            return None
        self._note("stale_reclick")
        return super()._image(hwnd, row, folder)

    def _save_preview(self, preview, control, folder):
        self.stale_preview = False
        reused = preview in self.reused
        if reused and self._owns(preview):
            # Refresh a raised toolbar early without switching to a different window.
            button = self.downloader._find_preview_button(control, ("保存", "Save"))
            if button is None and not self.stop.wait(.3) and self._owns(preview):
                control = next((c for h, c in self.downloader._preview_windows(recheck=True)
                                if h == preview), control)
        path = super()._save_preview(preview, control, folder)
        if path or not reused or not self.stale_preview:
            return path
        if self.deadline - time.monotonic() <= 1 or self.stop.wait(1) or not self._owns(preview):
            return None
        self._note("stale_retry")
        self.stale_preview = False
        path = super()._save_preview(preview, control, folder)
        self.retry_raised = self.stale_preview
        return path

    def _write_dialog(self, dlg, dialog, preview, folder):
        import win32gui
        edit = dlg.EditControl(AutomationId="1001", searchDepth=8)
        if not edit.Exists(1.0):
            edit = self.downloader._file_name_edit(dlg)
            if edit is None or not any(x in (edit.Name or "") for x in ("文件名", "File name")):
                self._note("missing_edit")
                return None
        ok = win32gui.GetDlgItem(dialog, 1)
        field = edit.NativeWindowHandle
        if (not ok or not field or not win32gui.IsChild(dialog, field) or not win32gui.IsChild(dialog, ok)
                or not win32gui.GetWindowText(ok).replace("&", "").startswith(("保存", "Save"))
                or not self._save_dialog(preview, dialog)):
            self._note("wrong_controls")
            return None
        value = edit.GetValuePattern()
        default_raw = value.Value or ""
        default_match = None
        if self.photo_source and self.photo_source.export_id:
            default_leaf = re.split(r"[\\/]", default_raw)[-1]
            default_match = PictureSave._dialog_message.fullmatch(default_leaf)
            if default_match and default_match["message"] != self.photo_source.export_id:
                self.stale_preview = True
                self._note("stale_preview")
                return None
        suffix = Path(default_raw).suffix.lower()
        if suffix not in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"):
            suffix = ".jpg"
        target = folder / f"image-{self.attempts}{suffix}"
        if target.exists() or target.is_symlink():
            return None
        try:
            value.SetValue(str(target))
        except Exception:  # noqa: BLE001 - UI Automation may reject SetValue.
            if not self._save_dialog(preview, dialog):
                return None
            win32gui.SendMessage(field, 0x000C, 0, str(target))  # WM_SETTEXT
        if (value.Value != str(target) or self.stop.is_set() or time.monotonic() >= self.deadline
                or not self._save_dialog(preview, dialog)):
            self._note("rejected_path")
            return None
        fallback = PictureSave(Path.home() / "Pictures") if self.expected_files else None
        # BM_CLICK on this dialog's Save button avoids all global pointer input.
        win32gui.PostMessage(ok, 0x00F5, 0, 0)
        self._note("confirm_save")
        # While the picker is closing there can be no foreground window.
        # The client may choose its own default filename. Observe only this save operation.
        until = min(self.deadline, time.monotonic() + 5)
        size = 0
        while time.monotonic() < until and not self.stop.is_set():
            if not win32gui.IsWindowVisible(dialog):
                if target.is_file():
                    try:
                        current = target.stat().st_size
                        if size and size == current:
                            if (self.photo_source and self.photo_source.export_id and default_match
                                    and suffix in (".jpg", ".jpeg") and 0 < size <= 24 << 20
                                    and not _redirect(target.lstat()) and target.stat().st_nlink == 1):
                                data = target.read_bytes()
                                if self.photo_source.check_jpeg(data):
                                    self.photo_receipt = (default_match["message"], hashlib.sha256(data).digest())
                            return target
                        size = current
                    except OSError:
                        pass
                elif fallback and fallback.collect(target, self.expected_files, photo=self.photo_source):
                    self.photo_receipt = fallback.receipt
                    self._note("default_save")
                    return target
                elif not self.stats.get("awaiting_file"):
                    self._note("awaiting_file")
            elif win32gui.GetForegroundWindow() not in (dialog, preview, 0):
                child = win32gui.GetForegroundWindow()
                if (child and self._owns(child) and win32gui.GetClassName(child) == "#32770"
                        and win32gui.GetWindow(child, 4) == dialog):
                    self._note("additional_dialog")
                    self._close(child)
                    break
            time.sleep(.08)
        self._note("picker_open" if win32gui.IsWindowVisible(dialog) else "picker_closed")
        self._note("no_file")
        return None
