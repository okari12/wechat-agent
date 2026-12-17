"""Local Windows desktop operations and account-bound cache maintenance."""
import hashlib
import io
import json
import multiprocessing
import os
from pathlib import Path
import re
import stat
import time
import wave


def prepare_window(hwnd):
    from wechatauto.uia_driver import WeChatUIA

    class BoundWindow(WeChatUIA):
        def _paste_landed(self, ctrl, text):
            import win32gui
            result = super()._paste_landed(ctrl, text)
            if (self.cancelled() or win32gui.GetForegroundWindow() != self.hwnd
                    or self.current_chat() != self.target or self.cancelled()):
                raise RuntimeError("Target changed before submit")
            return result

        def _activate(self, win):
            import win32gui
            if win32gui.GetForegroundWindow() != self.hwnd or win32gui.IsIconic(self.hwnd):
                super()._activate(win)

        def ensure_window(self, wake=False, timeout=None):
            # Only use the verified live window. Do not fall back to auto-login or OCR.
            if not super().ensure_window(wake=False, timeout=timeout):
                return False
            return not self.cancelled()

        def cancelled(self):
            return False

    ui = BoundWindow(hwnd=hwnd)
    ui._win = ui._find_main()
    if ui._win is None:
        raise RuntimeError("WeChat window unavailable")
    return ui


def select_target(ui, title, group, stop, deadline):
    def valid():
        return not stop.is_set() and time.time() < deadline

    ui.cancelled = lambda: not valid()
    ui.target = title
    if not valid() or not ui.ensure_window() or not valid():
        return False
    if ui.current_chat() != title:
        if not valid() or not ui.open_chat(title, section="群聊" if group else None, retries=1):
            return False
    return ui.current_chat() == title and valid()


def _desktop(pipe, cancelled):
    """Own all UIA objects on one thread in a replaceable process."""
    from wechatauto.guia import WeChatGUI
    from .voice import RecordingUnresolved, VoiceChat, send_clips
    try:
        ui = prepare_window(WeChatGUI().main_hwnd)
        pipe.send("ready")
        while True:
            title, group, text, clips, deadline = pipe.recv()
            desktop = None
            result = "target"
            try:
                if select_target(ui, title, group, cancelled, deadline):
                    if clips:
                        desktop = VoiceChat(ui, title)
                        if ui.cancelled():
                            raise RuntimeError("expired")
                        pipe.send("recording")
                        # The supervisor must see this transition before mic changes.
                        if not pipe.recv():
                            return
                        desktop.stop = cancelled
                        send_clips(desktop, clips)
                        result = "confirmed"
                    else:
                        ui._send_attempted = False
                        pipe.send("sending")
                        if not pipe.recv():
                            return
                        try:
                            ui.send_text(text)
                        finally:
                            if ui._send_attempted:
                                result = "verify"
            except RecordingUnresolved:
                result = "unsafe"
            except Exception:
                if desktop is not None:
                    result = "uncertain" if desktop.submitted else "before"
            pipe.send(result)
    except (EOFError, OSError):
        pass
    finally:
        pipe.close()


def idle_seconds():
    import win32api
    return ((win32api.GetTickCount() - win32api.GetLastInputInfo()) & 0xffffffff) / 1000


class DesktopSender:
    def __init__(self, stop, report):
        self.stop, self.report = stop, report
        self.ctx = multiprocessing.get_context("spawn")
        self.process = None
        self.blocked = False
        self.recoveries = 0

    def close(self):
        if self.process is None:
            return
        self.cancelled.set()
        self.pipe.close()
        self.process.join(.3)
        if self.process.is_alive() and not self.blocked:
            self.process.terminate()
            self.process.join(1)
        self.process = None

    def wait(self, seconds):
        until = time.monotonic() + seconds
        while not self.stop.is_set() and time.monotonic() < until:
            if self.pipe.poll(.05):
                return self.pipe.recv()
        raise TimeoutError()

    def connect(self, recovery=False):
        self.close()
        for _ in range(3):
            if self.stop.is_set() or self.blocked:
                break
            if recovery:
                self.recoveries += 1
                self.report("重连微信", self.recoveries)
            self.pipe, child = self.ctx.Pipe()
            self.cancelled = self.ctx.Event()
            self.process = self.ctx.Process(target=_desktop, args=(child, self.cancelled), daemon=True)
            self.process.start()
            child.close()
            try:
                if self.wait(4) == "ready":
                    self.report("已连接", self.recoveries)
                    return True
            except (OSError, EOFError, TimeoutError):
                pass
            self.close()
            recovery = True
        self.blocked = True
        self.report("桌面连接失败，请检查微信后重新启动", self.recoveries)
        return False

    def send(self, title, group, text, clips, deadline):
        if self.blocked:
            return "managed_paused"
        duration = 0
        if clips:
            with wave.open(io.BytesIO(clips[0])) as audio:
                duration = audio.getnframes() / audio.getframerate()
        for attempt in range(2):
            if idle_seconds() < 2:
                self.report("等待用户空闲", self.recoveries)
                while idle_seconds() < 2 and time.time() < deadline and not self.stop.wait(.1):
                    pass
            if self.stop.is_set() or time.time() >= deadline:
                return "managed_expired"
            stage = "target"
            self.report("定位微信会话", self.recoveries)
            try:
                self.pipe.send((title, group, text, clips, deadline))
                stage = self.wait(5)
                if stage == "recording":
                    self.report("正在录音", self.recoveries)
                    self.pipe.send(True)
                    stage = self.wait(duration + 5)
                elif stage == "sending":
                    self.report("正在发送", self.recoveries)
                    self.pipe.send(True)
                    stage = self.wait(5)
            except (TimeoutError, EOFError, OSError):
                self.cancelled.set()
                if stage == "recording":
                    stage = "unsafe"
                elif stage == "sending":
                    self.connect(True)
                    return "verify"
            if stage == "unsafe":
                self.blocked = True
                self.report("发送已暂停，请检查微信录音和麦克风后重新启动", self.recoveries)
                return "managed_recording_unresolved"
            if stage in ("confirmed", "verify", "uncertain"):
                return stage
            if stage == "before":
                if not attempt and self.connect(True):
                    continue
                return "managed_voice_before_submit"
            if not self.connect(True) or attempt:
                break
        return "managed_target_unavailable"


# Never accept a path from a chat, the server, or the policy file.
_CACHE_DATE = r"cache/\d{4}-(?:0[1-9]|1[0-2])"
_HASH = r"[a-fA-F0-9]{32}"
_CACHE_BRANCH = re.compile(
    rf"(?:temp/head_image|{_CACHE_DATE}(?:/HttpResource|/Emoticon(?:/[a-fA-F0-9]{{2}})?"
    rf"|/Message(?:/{_HASH}(?:/Thumb|/Bubble)?)?)?)"
)
_DISPOSABLE = re.compile(
    rf"(?:temp/(?:[a-zA-Z0-9_-]{{1,100}}\.(?:tmp|temp)|head_image/{_HASH})"
    rf"|{_CACHE_DATE}/(?:(?:HttpResource|Emoticon/[a-fA-F0-9]{{2}})/{_HASH}"
    rf"|Message/{_HASH}/(?:Bubble/(?:{_HASH}|\d{{1,12}}_\d{{10}})_b\.dat|Thumb/\d{{1,12}}_\d{{10}}_thumb\.jpg)))"
)


def _redirect(st):
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _directory(path):
    st = path.lstat()
    return stat.S_ISDIR(st.st_mode) and not _redirect(st)


class CacheRetention:
    """Bounded maintenance on the existing heartbeat. A missing/invalid opt-in does nothing."""

    def __init__(self, local, account):
        self.local = local
        self.account = account
        self.key = hashlib.sha256(account.encode()).hexdigest()
        self._scan = None
        self._due = 0

    def _enabled(self, root):
        policy = self.local / "cache-retention.json"
        if not self.account or not policy.exists():
            return False
        meta = policy.lstat()
        if not stat.S_ISREG(meta.st_mode) or meta.st_size > 256 or _redirect(meta):
            return False
        if json.loads(policy.read_bytes()) != {"days": 30, "account": self.key}:
            return False
        if (self.local / "delivery-account").read_text("ascii").strip() != self.key:
            return False
        docs = Path.home() / "Documents"
        return (root.parent == docs / "xwechat_files"
                and re.fullmatch(re.escape(self.account) + r"_[A-Za-z0-9]{4}", root.name)
                and all(_directory(p) for p in (docs, root.parent, root, root / "db_storage"))
                and root.resolve(strict=True) == root)

    def _walk(self, directory):
        try:
            if not _directory(directory) or directory.resolve(strict=True) != directory:
                return
            with os.scandir(directory) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    rel = path.relative_to(self.root).as_posix()
                    if _CACHE_BRANCH.fullmatch(rel):
                        yield None
                        yield from self._walk(path)
                    else:
                        yield path if _DISPOSABLE.fullmatch(rel) else None
        except FileNotFoundError:
            return
        except OSError:
            self.stats["errors"] += 1

    def _files(self):
        for branch in ("cache", "temp"):
            yield from self._walk(self.root / branch)

    def _consider(self, path, dry_run):
        st = path.lstat()
        if (_redirect(st) or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1
                or max(st.st_mtime, st.st_atime, st.st_ctime, getattr(st, "st_birthtime", 0)) >= self.cutoff):
            return
        # A parent or file may have been replaced while this scan yielded to a heartbeat.
        branch = (p for p in path.parents if self.root in p.parents)
        if path.resolve(strict=True) != path or not all(_directory(p) for p in branch):
            return
        current = path.lstat()
        if (_redirect(current) or current.st_nlink != 1 or current != st
                or current.st_mtime_ns != st.st_mtime_ns or current.st_atime_ns != st.st_atime_ns):
            return
        self.stats["eligible"] += 1
        if not dry_run:
            path.unlink()
            self.stats["removed"] += 1
            self.stats["bytes"] += st.st_size

    def _reset(self):
        if self._scan:
            self._scan.close()
        self._scan = None

    def step(self, account_dir, *, now=None, dry_run=False, limit=256):
        """Process at most one slice. Recheck the account and policy before every slice."""
        now = time.time() if now is None else now
        if not account_dir or now < self._due:
            return None
        try:
            root = Path(account_dir)
            if not self._enabled(root):
                self._reset()
                return None
            if self._scan is None or (root, dry_run) != (self.root, self.dry_run):
                self._reset()
                self.root, self.dry_run = root, dry_run
                self.cutoff = now - 30 * 86400
                self.stats = dict(checked=0, eligible=0, removed=0, bytes=0, errors=0)
                self._scan = self._files()
            until = time.monotonic() + 0.08
            for _ in range(limit):
                try:
                    path = next(self._scan)
                except StopIteration:
                    self._reset()
                    self._due = now + 86400
                    return dict(self.stats)
                if path is not None:
                    self.stats["checked"] += 1
                    try:
                        self._consider(path, dry_run)
                    except OSError:
                        self.stats["errors"] += 1
                if time.monotonic() >= until:
                    break
        except (ValueError, RuntimeError, OSError):
            self._reset()
            self._due = now + 300
        return None
