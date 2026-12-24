"""Local Windows desktop operations and account-bound cache maintenance."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import html
import io
import json
import multiprocessing
import os
import queue
from pathlib import Path
import re
import stat
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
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


# Merged records are separate WeChat windows. A plain image or the last visible
# bubble in the conversation must never serve as a fallback for an embedded image.
def _record_xml(node):
    for _ in range(4):
        if node is None:
            return None
        if node.tag == "recordinfo":
            return node
        child = node.find("recordinfo")
        if child is not None:
            return child
        if node.find("recorditem") is not None:
            node = node.find("recorditem")
            continue
        raw = (node.text or "").strip()
        for _ in range(2):
            if not raw.startswith("&"):
                break
            raw = html.unescape(raw).strip()
        if not raw.startswith("<") or "<!DOCTYPE" in raw or len(raw) > 120_000:
            return None
        try:
            node = ET.fromstring(raw)
        except (ET.ParseError, ValueError):
            return None
    return None


def parse_at_user_ids(raw_source: str) -> tuple[str, ...]:
    """Extract real wxids from WeChat `<msgsource><atuserlist>` XML (excluding `notify@all`)."""
    text = (raw_source or "").strip()
    if not text or "<!DOCTYPE" in text or len(text) > 65536:
        return ()
    raw_list = ""
    start = text.find("<msgsource")
    if start >= 0:
        try:
            root = ET.fromstring(re.sub(r"<\?xml[^?]*\?>", "", text[start:]))
            node = root.find("atuserlist")
            if node is not None and node.text:
                raw_list = html.unescape(node.text).strip()
        except (ET.ParseError, ValueError):
            raw_list = ""
    if not raw_list:
        match = re.search(r"<atuserlist>(.*?)</atuserlist>", text, re.S)
        if match:
            inner = re.sub(r"^<!\[CDATA\[(.*)\]\]>$", r"\1", match.group(1).strip(), flags=re.S)
            raw_list = html.unescape(inner).strip()
    if not raw_list:
        return ()
    out: list[str] = []
    for part in raw_list.split(","):
        uid = part.strip()
        if not uid or uid.lower() == "notify@all":
            continue
        if uid not in out:
            out.append(uid)
    return tuple(out)


def _app_message(raw):
    if not raw or len(raw) > 120_000 or "<!DOCTYPE" in raw:
        return None
    offset = raw.find("<msg")
    if offset < 0:
        offset = raw.find("<appmsg")
    if offset < 0:
        return None
    try:
        root = ET.fromstring(re.sub(r"<\?xml[^?]*\?>", "", raw[offset:]))
    except (ET.ParseError, ValueError):
        return None
    return root if root.tag == "appmsg" else root.find("appmsg")


@dataclass(frozen=True)
class _Entry:
    path: str
    kind: str
    title: str
    desc: str
    sender: str
    children: tuple


MAX_ARCHIVE_IMAGES = 24  # Protocol limit shared with the gateway. Model turns have their own cap.


@dataclass(frozen=True)
class ForwardRecord:
    title: str
    preview: str
    entries: tuple
    images: dict

    @property
    def paths(self):
        return tuple(self.images)

    def summary(self):
        """Compatibility text for older servers and unresolved quoted previews."""
        def render(entries, indent=""):
            for row in entries:
                body = {"2": "[图片]", "4": "[视频]", "17": "[嵌套聊天记录] " + row.title}.get(
                    row.kind, row.desc or row.title)
                if body:
                    yield f"{indent}[{row.sender}] {body[:280]}"
                yield from render(row.children, indent + "  ")
        text = "\n".join(render(self.entries)) or self.preview[:600]
        return ("[转发聊天记录] " + self.title[:180] + "\n" + text[:6000]).strip()

    @classmethod
    def parse(cls, raw):
        app = _app_message(raw)
        if app is None or not (app.findtext("type") == "19" or (
                app.findtext("type") == "40" and app.findtext("realinnertype") == "19")):
            return None
        images = {}
        remaining = 512

        def scan(info, parent="", depth=0):
            nonlocal remaining
            rows = []
            if info is None:
                return ()
            for index, item in enumerate(info.findall("datalist/dataitem"), 1):
                if remaining <= 0:
                    break
                remaining -= 1
                path = f"{parent}.{index}" if parent else str(index)
                kind = (item.get("datatype") or "").strip()
                children = ()
                checks = []
                if kind == "17" and depth < 4:
                    nested = _record_xml(item.find("recordxml"))
                    if nested is None:
                        nested = item.find("recordinfo")
                    children = scan(nested, path, depth + 1)
                elif kind == "2" and len(images) < MAX_ARCHIVE_IMAGES:
                    for md5, size in (("fullmd5", "datasize"), ("thumbfullmd5", "thumbsize")):
                        digest = item.findtext(md5, "").strip().lower()
                        length = item.findtext(size, "").strip()
                        if re.fullmatch("[0-9a-f]{32}", digest) and re.fullmatch("[0-9]{1,9}", length):
                            checks.append((int(length), digest))
                    images[path] = tuple(checks)
                name = item.findtext("sourcename", "").strip() or "群友"
                when = item.findtext("sourcetime", "").strip()
                sender = f"{when} {name}" if when else name
                rows.append(_Entry(path, kind, item.findtext("datatitle", "").strip(),
                                   item.findtext("datadesc", "").strip(), sender[:100], children))
            return tuple(rows)

        entries = scan(_record_xml(app.find("recorditem")))
        return cls(app.findtext("title", "").strip(), app.findtext("des", "").strip(), entries, images)


@dataclass(frozen=True)
class RecordFiles:
    """Local attachment identity from a scoped WeChatDB row, never from a forwarded XML field."""
    account: Path
    parts: tuple

    @classmethod
    def from_row(cls, db, room, row, sid):
        if (not room or not re.fullmatch(r"[1-9][0-9]{0,19}", str(sid))
                or not row or str(row.get("server_id") or "") != str(sid)):
            return None
        info = row.get("packed_info")
        if not isinstance(info, bytes) or len(info) > 4096:
            return None
        names = re.findall(rb"(?<![a-fA-F0-9])[a-fA-F0-9]{16}(?![a-fA-F0-9])", info)
        if len(names) != 1:
            return None
        try:
            root = Path(db.account_dir)
            if not root.is_absolute():
                return None
            month = datetime.fromtimestamp(int(row["create_time"]), timezone(timedelta(hours=8))).strftime("%Y-%m")
        except (KeyError, AttributeError, TypeError, ValueError, OSError, OverflowError):
            return None
        chat = hashlib.md5(room.encode("utf8"), usedforsecurity=False).hexdigest()
        return cls(root, ("msg", "attach", chat, month, "Rec", names[0].decode("ascii"), "Img"))

    def read(self, record, folder, decode, stats, *, skip=()):
        directory = self.account
        try:
            if not _directory(directory):
                return
            for part in self.parts:
                directory = directory / part
                if not _directory(directory):
                    return
        except OSError:
            stats["cache_absent"] = len(record.images)
            return
        for key, checks in record.images.items():
            if key in skip or not checks:
                continue
            name = "_".join(str(int(i) - 1) for i in key.split("."))
            seen = False
            for suffix in ("", "_t"):
                path = directory / (name + suffix)
                try:
                    info = path.lstat()
                    if (_redirect(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                            or not 0 < info.st_size <= (24 << 20) + 4096):
                        continue
                    seen = True
                    with path.open("rb") as stream:
                        head = stream.read(8)
                        if head.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF8", b"RIFF")):
                            data = head + stream.read(24 << 20)
                        elif decode is not None:
                            data = decode(str(path))
                        else:
                            continue
                    if not data or (len(data), hashlib.md5(data, usedforsecurity=False).hexdigest()) not in checks:
                        continue
                    # Leave the client-owned files in place. Only the private copy is removed.
                    target = folder / ("cached-" + name + ".img")
                    with target.open("xb") as f:
                        f.write(data)
                except Exception:
                    continue
                stats["from_cache"] = stats.get("from_cache", 0) + 1
                yield key, target
                break
            else:
                label = "cache_unreadable" if seen else "cache_absent"
                stats[label] = stats.get(label, 0) + 1


class RecordReader:
    """Try client files before constructing a desktop object or taking the UI lock."""
    def __init__(self, files, decode, desktop):
        self.files, self.decode, self.desktop = files, decode, desktop
        self.accepted, self.stats = set(), {}

    def export(self, record, folder):
        if self.files:
            yield from self.files.read(record, folder, self.decode, self.stats)
        if any(checks and key not in self.accepted for key, checks in record.images.items()):
            yield from self.desktop(self, record, folder)


def needs_record_images(payload, original=""):
    """Use text first. Never let words inside a shared record activate the desktop."""
    if payload.get("isGroup") and not (original and payload.get("mentioned")):
        return False
    raw = payload.get("rawPayload", "")
    question = ""
    if original:
        app = _app_message(raw)
        if app is None or app.findtext("type") != "57":
            return False
        question = app.findtext("title", "")
    record = ForwardRecord.parse(original or raw)
    if not record or not any(record.images.values()):
        return False
    if re.search(r"只(?:看|读|要|总结)文字|忽略(?:图片|截图)|不用看图", question):
        return False
    if re.search(r"图片|图[里中上片文表像]|[这那的看读识配截张]图|(?:第|最后).{1,4}张|照片|相片|画面|识图|OCR|image|photo|screenshot", question, re.I):
        return True

    def texts(entries):
        return sum(int(e.kind == "1" and bool(e.desc.strip() or e.title.strip())) + texts(e.children)
                   for e in entries)

    return len(record.images) > texts(record.entries)


def attach_forward_images(payload, desktop, encode, temp_root, *, source=None):
    """Validate a WeChat export before resizing. XML never provides a path or a download URL."""
    if payload.get("rawMsgType") in ("文本", "text", "legacy_text", "1"):
        return
    raw = payload.get("rawPayload", "")
    if source is not None:
        sid, original = source
        quote = _app_message(raw)
        if (quote is None or quote.findtext("type") != "57" or quote.findtext("refermsg/type") != "49"
                or not re.fullmatch(r"[1-9]\d{0,19}", sid) or quote.findtext("refermsg/svrid") != sid):
            return
        raw = original
    record = ForwardRecord.parse(raw)
    if not record or not any(record.images.values()):
        return
    result = {}
    total = 0
    try:
        Path(temp_root).mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="record-", dir=temp_root) as folder:
            root = Path(folder).resolve()
            for candidates, exported in desktop.export(record, root):
                keys = (candidates,) if isinstance(candidates, str) else candidates
                if not any(key not in result and record.images.get(key) for key in keys):
                    continue
                path = Path(exported)
                if path.parent.resolve() != root or _redirect(path.lstat()) or not path.is_file():
                    continue
                length = path.stat().st_size
                if not 0 < length <= 24 * 1024 * 1024:
                    continue
                # WeChat supplies MD5 for the original and thumbnail. Compare only
                # a fresh, in-scope export, never use the digest to search storage.
                digest = hashlib.md5(path.read_bytes(), usedforsecurity=False).hexdigest()
                matches = [key for key in keys if (length, digest) in record.images.get(key, ())]
                if not matches:
                    continue
                data, mime = encode(path)
                size = (len(data) * 3) // 4
                if not 0 < size <= 8 * 1024 * 1024 or total + size > 24 * 1024 * 1024:
                    continue
                for key in matches:
                    if key not in result and total + size <= 24 * 1024 * 1024:
                        result[key] = dict(recordPath=key, imageBase64=data, imageMime=mime)
                        if isinstance(desktop, (RecordReader, RecordViewer)):
                            desktop.accepted.add(key)
                        total += size
                if len(result) == len(record.images):
                    break
    except Exception as exc:
        print("[record] export stopped", type(exc).__name__, flush=True)
    if result:
        payload["forwardImages"] = [result[key] for key in record.paths if key in result]
        if source is not None:
            payload["forwardSourceServerMsgId"] = sid
    print("[record] readable", len(result), "of", len(record.paths), flush=True)


def lookup_forward(db, room, sid, decode, *, anchors=None, locations=None):
    """Locate the earlier card by room, shard and server id. A timestamp is not an id."""
    if not room or not re.fullmatch(r"[1-9]\d{0,19}", sid):
        return ""
    try:
        recent = db.get_messages(room, limit=750 if locations is not None else 250)
        for index, message in enumerate(recent):
            if message.get("type") != "文件/链接/卡片":
                continue
            current_id = str(message.get("server_id") or "")
            if current_id and current_id != sid:
                continue
            row = db.get_message_row(room, message["local_id"], shard=message.get("shard"))
            if not row or str(row.get("server_id") or "") != sid:
                continue
            raw = decode(row["content"])
            if "<recorditem" in raw and ForwardRecord.parse(raw):
                if locations is not None:
                    locations.append(RecordFiles.from_row(db, room, row, sid))
                if anchors is not None:
                    anchors.update(message_anchors(recent, index))
                return raw
    except Exception as exc:
        print("[record] lookup failed", type(exc).__name__, flush=True)
    return ""


def _compact(text):
    return re.sub(r"\s+", "", text or "").replace("：", ":")


def message_anchors(recent, target):
    """Compare only unique adjacent texts from the same scoped DB query, never log them."""
    offsets = {}
    for i, row in enumerate(recent):
        if row.get("type") == "文本":
            value = re.sub(r"^[a-zA-Z0-9_-]{2,64}:\s*\n", "", str(row.get("content") or ""))
            key = _compact(value)
            if len(key) >= 3:
                offsets[key] = target - i if key not in offsets else None
    return {name: offset for name, offset in offsets.items() if offset is not None}


def _aligned_row(rows, anchors):
    votes = {}
    for i, (kind, name) in enumerate(rows):
        if kind == "mmui::ChatTextItemView":
            key = _compact(name)
            if key in anchors:
                votes.setdefault(i - anchors[key], set()).add(key)
    best = max(map(len, votes.values()), default=0)
    indices = [i for i, keys in votes.items() if len(keys) == best]
    return (indices[0] if best >= 2 and len(indices) == 1 else None), votes


def locate_photo(rows, pictures, rank, anchors):
    """Return a candidate row or a signed wheel distance. Export verification remains mandatory."""
    index, _ = _aligned_row(rows, anchors)
    if index is not None:
        if index in pictures:
            return index, 0
        if index < 0:
            return None, 7 if index <= -6 else 4 if index <= -3 else 2
        if index >= len(rows):
            return None, -2
    if 0 <= rank < len(pictures):
        return pictures[-1-rank], 0
    return None, 3


def locate_record(rows, record, anchors, *, last=1):
    """Infer where the card should be relative to the current WeChat viewport."""
    index, votes = _aligned_row(rows, anchors)
    hits = [i for i, (kind, name) in enumerate(rows)
            if record_matches(kind, name, record.title, record.preview)]
    if index is not None:
        if index < 0 or index >= len(rows):
            return None, 1 if index < 0 else -1
        if index in hits or record_matches(*rows[index], record.title, record.preview, aligned=True):
            return index, 0
    if len(hits) == 1:
        return hits[0], 0
    if votes and all(i < 0 for i in votes):
        return None, 1
    if votes and all(i >= len(rows) for i in votes):
        return None, -1
    return None, last


def record_matches(kind, name, title, preview, *, aligned=False):
    if kind not in ("mmui::ChatBubbleItemView", "mmui::ChatBubbleReferItemView",
                    "mmui::ChatRecordItemView", "mmui::ChatHistoryItemView"):
        return False
    header, content = _compact(title), _compact(name)
    if not header.endswith("聊天记录"):
        return False
    if aligned and (content in ("聊天记录", "[聊天记录]", header) or content.startswith(header)):
        return True
    if header not in content:
        return False
    # Do not click text, a quote, or a share that merely mentions a record.
    anchors = [_compact(s) for s in preview.splitlines() if len(_compact(s)) >= 3]
    return bool(anchors) and all(s[:16] in content for s in anchors[:2])


def _has_jpeg_trailer(data):
    return len(data) >= 26 and data[-26:-24] == b"\xff\xd9"


class PictureSave:
    """WeChat may ignore the requested path and create a new file in Pictures."""
    # Forwarded records use save time. Main-chat images use message time + local id.
    _name = re.compile(r"微信图片_(?:(?P<saved>\d{4}-\d\d-\d\d_\d{6})_\d{3}|"
                       r"(?P<message>\d{14}_[1-9]\d{0,18})_\d{1,10})\.(?:jpe?g|png|webp|gif|bmp)", re.I)
    _dialog_message = re.compile(
        r"微信图片_(?P<message>\d{14}_[1-9]\d{0,18})_\d{1,10}(?:\.(?:jpe?g|png|webp|gif|bmp))?",
        re.I,
    )

    def __init__(self, directory):
        self.directory = directory
        self.started = time.time()
        self.before = self._names()
        self.new = set()
        self.receipt = None

    def _names(self):
        try:
            if _directory(self.directory):
                return {name for name in os.listdir(self.directory) if self._name.fullmatch(name)}
        except OSError:
            pass
        return None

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


@dataclass(frozen=True)
class PhotoSource:
    """Bind the preview to a scoped DB row. Its screen position alone grants no access."""
    index: int
    checks: tuple
    export_id: str = ""
    thumbnail: tuple = ()

    @staticmethod
    def _metadata(raw):
        if not raw or len(raw) > 120_000 or "<!DOCTYPE" in raw or "<msg" not in raw:
            return (), ()
        try:
            element = ET.fromstring(raw[raw.index("<msg"):]).find("img")
        except ET.ParseError:
            return (), ()
        if element is None:
            return (), ()
        digest = element.get("md5", "").lower()
        if not re.fullmatch("[0-9a-f]{32}", digest):
            return (), ()
        sizes = [element.get(key, "") for key in ("length", "hdlength")]
        checks = tuple(dict.fromkeys((int(v), digest) for v in sizes
                                     if re.fullmatch(r"[1-9]\d{0,7}", v) and int(v) <= 24 << 20))
        # The Windows client may re-encode the mid-size image when no HD original exists.
        dims = [element.get(key, "") for key in ("cdnthumbwidth", "cdnthumbheight")]
        if (sizes[1] in ("", "0") and re.fullmatch(r"[1-9]\d{0,7}", element.get("hevc_mid_size", ""))
                and all(re.fullmatch(r"\d{2,4}", d) and 64 <= int(d) <= 2048 for d in dims)):
            return checks, tuple(map(int, dims))
        return checks, ()

    @classmethod
    def from_xml(cls, raw):
        return cls._metadata(raw)[0]

    @classmethod
    def resolve(cls, db, body, msg, decode, *, anchors=None):
        room = body["conversationId"]
        local, shard = msg.get("local_id"), msg.get("shard")
        if not local or not body.get("serverMsgId"):
            return None
        row = db.get_message_row(room, local, shard=shard)
        if not row or str(row.get("server_id") or "") != body["serverMsgId"]:
            return None
        checks, thumb = cls._metadata(decode(row.get("content")))
        if not checks:
            return None
        recent = sorted(db.get_messages(room, limit=120), key=lambda r: int(r.get("sort_seq") or 0), reverse=True)
        photos = ((i, r) for i, r in enumerate(recent) if r.get("type") == "图片")
        for index, (position, current) in enumerate(photos):
            if current.get("local_id") != local or current.get("shard") != shard:
                continue
            if (str(current.get("server_id") or body["serverMsgId"]) != body["serverMsgId"]
                    or current.get("sort_seq") != msg.get("sort_seq")):
                return None
            created = row.get("create_time")
            export_id = ""
            if (isinstance(created, int) and 0 < created < 1 << 32
                    and re.fullmatch(r"[1-9]\d{0,18}", str(local))):
                export_id = time.strftime("%Y%m%d%H%M%S", time.localtime(created)) + "_" + str(local)
            if anchors is not None and export_id:
                anchors.update(message_anchors(recent, position))
            return cls(index, checks, export_id, thumb)
        return None

    def accepts_size(self, size, *, allow_exact=False):
        # Only for an exact new export id. Never fall back from a failed digest at the original size
        # unless the export carries WeChat's 24-byte re-encode trailer.
        if not self.export_id or not self.thumbnail or len(self.checks) != 1:
            return False
        expected = self.checks[0][0]
        diff = abs(size - expected)
        return (diff >= 0 if allow_exact else diff > 0) and diff * 100 <= expected * 4

    def check_jpeg(self, data):
        has_trailer = _has_jpeg_trailer(data)
        if not self.accepts_size(len(data), allow_exact=has_trailer):
            return False
        # Some Windows exports append a 24-byte trailer. Decode only the image.
        if has_trailer:
            data = data[:-24]
        if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
            return False
        try:
            from PIL import Image
        except ImportError:
            return False
        try:
            with Image.open(io.BytesIO(data), formats=("JPEG",)) as image:
                w, h = image.size
                tw, th = self.thumbnail
                if w * h > 32_000_000 or abs(w * th - h * tw) > max(w, h):
                    return False
                image.load()
                return True
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            return False

    def matches(self, path, *, receipt=None):
        if not path:
            return False
        info = path.lstat()
        if (_redirect(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not 0 < info.st_size <= 24 << 20):
            return False
        if receipt is not None:
            data = path.read_bytes()
            return (self.accepts_size(len(data), allow_exact=_has_jpeg_trailer(data))
                    and receipt == (self.export_id, hashlib.sha256(data).digest()))
        if info.st_size not in {n for n, _ in self.checks}:
            return False
        return (info.st_size, hashlib.md5(path.read_bytes(), usedforsecurity=False).hexdigest()) in self.checks


class PhotoWorker:
    """Commit the small envelope inline. Only this bounded worker touches image bytes."""

    def __init__(self, inbound, stop, send, read, *, capacity=12):
        self.inbound, self.stop, self.send, self.read = inbound, stop, send, read
        self.jobs = queue.Queue(maxsize=capacity)
        self.sending = threading.Event()
        self.interrupted = threading.Event()
        self.active = set()
        self.lock = threading.Lock()
        threading.Thread(target=self._run, name="wechat-photos", daemon=True).start()

    def submit(self, payload, msg):
        # Do not retain raw XML, user-controlled paths or any upload in the task.
        fields = ("eventId", "accountId", "conversationId", "senderId", "senderName", "groupName",
                  "serverMsgId", "isGroup", "sourceTime", "rawMsgType")
        body = {key: payload[key] for key in fields if key in payload}
        result = self.send(dict(body, state="pending"))
        token = result.get("mediaId")
        if not token or not result.get("ok") or result.get("state") not in ("pending", "fetching"):
            return False
        body["mediaId"] = token
        with self.lock:
            if token in self.active:
                return False
            if not self.stop.is_set() and not self.jobs.full():
                self.active.add(token)
                self.jobs.put_nowait((body, msg, time.monotonic()))
                return True
        self.send(dict(body, state="failed"))
        return False

    def yield_desktop(self):
        self.sending.set()
        self.interrupted.set()

    def release_desktop(self):
        self.sending.clear()

    def is_set(self):
        return self.stop.is_set() or self.interrupted.is_set() or self.sending.is_set()

    def wait_for_idle(self, timeout=2.0):
        # The prior export or outbound may itself have just moved the pointer.
        deadline = time.monotonic() + timeout
        while not self.is_set() and time.monotonic() <= deadline:
            if idle_seconds() >= 1:
                return True
            self.stop.wait(.12)
        return False

    def _take(self, body, msg, since):
        if not self.stop.is_set() and time.monotonic() - since < 60:
            ack = self.send(dict(body, state="fetching"))
            if not ack.get("ok") or ack.get("state") != "fetching":
                return
            # Only a local send interrupt warrants one more attempt, on the exact same message.
            deadline = min(since + 60, time.monotonic() + 30)
            for _ in range(2):
                self.interrupted.clear()
                while self.sending.is_set() and time.monotonic() < deadline:
                    if self.stop.wait(.1):
                        break
                if self.stop.is_set() or self.sending.is_set() or time.monotonic() >= deadline:
                    break
                data, mime = self.read(body, msg)
                if data:
                    self.send(dict(body, state="ready", imageBase64=data, imageMime=mime))
                    return
                if not self.interrupted.is_set():
                    break
        self.send(dict(body, state="failed"))

    def _run(self):
        while True:
            try:
                body, msg, since = self.jobs.get(timeout=.5)
            except queue.Empty:
                if self.stop.is_set():
                    return
                continue
            try:
                self._take(body, msg, since)
            except Exception as exc:
                # A successful upload with a lost ACK stays ready on the server.
                print("[photo] unavailable", type(exc).__name__, flush=True)
                try:
                    self.send(dict(body, state="failed"))
                except Exception as error:
                    print("[photo] receipt unavailable", type(error).__name__, flush=True)
            finally:
                with self.lock:
                    self.active.discard(body["mediaId"])
                self.jobs.task_done()
                self.inbound.task_done()


class RecordSlot:
    """At most one slow export. Retain its original queue receipt until delivery."""
    def __init__(self, inbound, stop):
        self.inbound, self.stop = inbound, stop
        self.busy = threading.Lock()
        self.interrupt = threading.Event()

    def is_set(self):
        return self.stop.is_set() or self.interrupt.is_set()

    def yield_desktop(self):
        self.interrupt.set()

    def submit(self, work, *args):
        if self.stop.is_set() or not self.busy.acquire(blocking=False):
            return False
        self.interrupt.clear()

        def run():
            try:
                work(*args)
            except Exception as exc:
                print("[record] worker failed", type(exc).__name__, flush=True)
            finally:
                self.busy.release()
                self.inbound.task_done()

        try:
            threading.Thread(target=run, name="wechat-record", daemon=True).start()
        except RuntimeError:
            self.busy.release()
            return False
        return True


class RecordViewer:
    """Read only a matching card in a verified conversation, through WeChat's own preview."""

    def __init__(self, gui, downloader, title, group, stop, *, anchors=None, timeout=22):
        self.anchors = anchors or {}
        self.gui = gui
        self.downloader = downloader
        self.title, self.group = title, group
        self.stop = stop
        self.deadline = time.monotonic() + timeout
        self.attempts = 0
        self.stats = {}
        self.details = set()
        self.previous_previews = set()
        self.expected_files = ()
        self.photo_source = self.photo_receipt = None
        self.stale_preview = False
        self.reused = {}
        self.accepted = set()

    def _note(self, name):
        self.stats[name] = self.stats.get(name, 0) + 1

    def _owns(self, hwnd, point=None):
        import win32gui
        import win32process
        if self.stop.is_set() or time.monotonic() >= self.deadline:
            self._note("stopped" if self.stop.is_set() else "deadline")
            return False
        if not hwnd or win32gui.GetForegroundWindow() != hwnd:
            self._note("focus_changed")
            return False
        if win32process.GetWindowThreadProcessId(hwnd)[1] != self.gui.pid:
            return False
        if point is not None:
            window = win32gui.WindowFromPoint(point)
            if not window or win32gui.GetAncestor(window, 2) != hwnd:
                self._note("overlay")
                return False
        return True

    @staticmethod
    def _windows():
        import uiautomation as auto
        return {c.NativeWindowHandle: c for c in auto.GetRootControl().GetChildren() if c.NativeWindowHandle}

    @staticmethod
    def _close(hwnd):
        import win32con
        import win32gui
        for _ in range(6):
            if not win32gui.IsWindow(hwnd) or win32gui.GetForegroundWindow():
                break
            time.sleep(.05)
        if win32gui.IsWindow(hwnd) and win32gui.GetForegroundWindow() == hwnd:
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
            time.sleep(.16)

    def _is_owned_save_dialog(self, preview, dialog):
        """Identify a #32770 Save dialog owned by `preview` even after deadline/focus loss."""
        if not preview or not dialog or dialog == preview:
            return False
        try:
            import win32con
            import win32gui
            import win32process
        except ImportError:
            return False
        try:
            if not win32gui.IsWindow(dialog) or not win32gui.IsWindowVisible(dialog):
                return False
            if win32process.GetWindowThreadProcessId(dialog)[1] != self.gui.pid:
                return False
            if win32gui.GetClassName(dialog) != "#32770":
                return False
            gw_owner = getattr(win32con, "GW_OWNER", 4)
            owner = dialog
            for _ in range(4):
                owner = win32gui.GetWindow(owner, gw_owner)
                if owner == preview:
                    return True
                if not owner:
                    break
        except Exception:
            return False
        return False

    def _dismiss_owned_dialogs(self, preview):
        """Close any lingering #32770 Save dialog owned by `preview` so WeChat never stays blocked."""
        if not preview:
            return False
        try:
            import win32con
            import win32gui
        except ImportError:
            return False
        candidates = []
        enum_windows = getattr(win32gui, "EnumWindows", None)
        if callable(enum_windows):
            try:
                enum_windows(lambda h, _: candidates.append(h) or True, None)
            except Exception:
                pass
        try:
            fg = win32gui.GetForegroundWindow()
            if fg and fg not in candidates:
                candidates.append(fg)
        except Exception:
            pass
        wm_close = getattr(win32con, "WM_CLOSE", 0x0010)
        closed = False
        for dialog in candidates:
            if not self._is_owned_save_dialog(preview, dialog):
                continue
            try:
                win32gui.PostMessage(dialog, wm_close, 0, 0)
                self._note("cleanup_save_dialog")
                closed = True
                for _ in range(8):
                    if not win32gui.IsWindow(dialog) or not win32gui.IsWindowVisible(dialog):
                        break
                    time.sleep(.08)
            except Exception:
                pass
        return closed

    def _leave(self, hwnd):
        """Close only windows we opened. Qt may instead raise an existing viewer."""
        parent = self.reused.pop(hwnd, None)
        self.details.discard(hwnd)
        # Always dismiss any late-arriving Save dialog owned by this preview first;
        # otherwise the modal #32770 keeps both preview and mmui::MainWindow disabled.
        dismissed = self._dismiss_owned_dialogs(hwnd)
        if parent is None:
            self._close(hwnd)
            # If a modal dialog just closed (or popped up right as we timed out),
            # foreground may not have snapped back to `hwnd` yet; ensure the preview
            # we opened ourselves is actually closed without touching other apps.
            try:
                import win32con
                import win32gui
                import win32process
                if (win32gui.IsWindow(hwnd) and win32gui.IsWindowVisible(hwnd)
                        and win32process.GetWindowThreadProcessId(hwnd)[1] == self.gui.pid):
                    if self._dismiss_owned_dialogs(hwnd):
                        dismissed = True
                    if win32gui.IsWindow(hwnd) and win32gui.IsWindowVisible(hwnd) and win32gui.IsWindowEnabled(hwnd):
                        win32gui.PostMessage(hwnd, getattr(win32con, "WM_CLOSE", 0x0010), 0, 0)
                        self._note("cleanup_preview")
                        time.sleep(.16)
            except Exception:
                pass
            if not dismissed:
                # Guard against a Save dialog that materializes a beat after clicking Save.
                self._dismiss_owned_dialogs(hwnd)
            return
        import win32gui
        import win32process
        if (self._owns(hwnd) and win32gui.IsWindow(parent) and win32gui.IsWindowEnabled(parent)
                and win32process.GetWindowThreadProcessId(parent)[1] == self.gui.pid):
            try:
                win32gui.SetForegroundWindow(parent)
                time.sleep(.16)
            except (OSError, win32gui.error):
                self._note("restore_skipped")

    def _detail_input(self, hwnd, point, *, wheel=0):
        """Qt may draw a transparent layer over the detail. Never click through to another app."""
        if hwnd not in self.details:
            return False
        return self._local_input(hwnd, point, wheel=wheel)

    def _local_input(self, hwnd, point, *, wheel=0):
        import win32gui
        if not self._owns(hwnd) or not win32gui.IsWindowEnabled(hwnd):
            return False
        x, y = win32gui.ScreenToClient(hwnd, point)
        _, _, width, height = win32gui.GetClientRect(hwnd)
        if not (0 < x < width and 0 < y < height):
            self._note("outside_detail")
            return False
        if wheel:
            screen = (point[0] & 0xffff) | ((point[1] & 0xffff) << 16)
            win32gui.PostMessage(hwnd, 0x020A, (wheel & 0xffff) << 16, screen)  # WM_MOUSEWHEEL
        else:
            client = x | (y << 16)
            win32gui.PostMessage(hwnd, 0x0200, 0, client)  # WM_MOUSEMOVE
            win32gui.PostMessage(hwnd, 0x0201, 1, client)  # WM_LBUTTONDOWN
            win32gui.PostMessage(hwnd, 0x0202, 0, client)  # WM_LBUTTONUP
            self._note("detail_click")
        return True

    def _click(self, hwnd, point):
        if self._owns(hwnd, point):
            self.gui._input.real_click(*point)
            return True
        return self._detail_input(hwnd, point)

    def _page_steps(self, rows, direction, steps):
        distances = [self.anchors[_compact(name)] * direction for kind, name in rows
                     if kind == "mmui::ChatTextItemView" and _compact(name) in self.anchors]
        if len(distances) >= 2 and min(distances) > 48:
            return 52 if min(distances) > 128 else 24
        return steps

    def _page(self, hwnd, panel, direction, steps=4):
        import win32api
        r = panel.BoundingRectangle
        point = ((r.left + r.right) // 2, (r.top + r.bottom) // 2)
        if not self._owns(hwnd, point):
            for _ in range(steps):
                if not self._detail_input(hwnd, point, wheel=direction * 120):
                    return False
                time.sleep(.04)
            self._note("detail_wheel")
            time.sleep(.2)
            return True
        win32api.SetCursorPos(point)
        time.sleep(.075)
        # WeChat coalesces a three-tick wheel delta into one scroll event.
        for _ in range(steps):
            if not self._owns(hwnd, point) or win32api.GetCursorPos() != point:
                return False
            self.ui._mouse_wheel(direction * 120)
            time.sleep(.009 if steps >= 24 else .035)
        time.sleep(.16)
        return True

    @staticmethod
    def _visible(panel):
        bounds = panel.BoundingRectangle
        for row in panel.GetChildren():
            r = row.BoundingRectangle
            if r.height() > 8 and bounds.top < (r.top + r.bottom) // 2 < bounds.bottom:
                yield row

    def _content_points(self, hwnd, row):
        rect = row.BoundingRectangle
        points = [self.ui._row_content_point(rect)]
        if hwnd in self.details or (getattr(row, "ClassName", "") == "mmui::ChatBubbleItemView"
                                    and "聊天记录" in (row.Name or "")):
            # The sender and timestamp can skew the pixel centroid. Record
            # bubbles are left-aligned, even when the original sender was self.
            alt = (rect.left + 110, rect.top + (rect.bottom - rect.top) * 7 // 12)
            if abs(alt[0] - points[0][0]) >= 16:
                points.append(alt)
                if hwnd in self.details and getattr(row, "ClassName", "") == "mmui::ChatImageItemView":
                    points.reverse()
        return [(x, y) for x, y in points if rect.left < x < rect.right and rect.top < y < rect.bottom]

    def _rewind(self, hwnd, panel):
        """A raised WeChat detail keeps its old scroll position, even across quotes."""
        previous = None
        for _ in range(5):
            if not self._owns(hwnd):
                return False
            stamp = tuple((r.ClassName, r.Name, r.BoundingRectangle.top) for r in self._visible(panel))
            if stamp and stamp == previous:
                return True
            previous = stamp
            if not self._page(hwnd, panel, 1, 24):
                return False
        return False

    def _open_record(self, hwnd, row, title, desc, *, verified=None):
        import win32gui
        if verified is None and not record_matches(row.ClassName, row.Name, title, desc):
            return None
        opened = self._windows()
        points = self._content_points(hwnd, row)
        if verified is not None:
            if (row.ClassName, row.Name) != verified:
                return None
        elif not record_matches(row.ClassName, row.Name, title, desc):
            return None
        if not points or not self._click(hwnd, points[0]):
            self._note("card_point_blocked")
            return None
        self._note("card_click")
        until = min(self.deadline, time.monotonic() + 2.0)
        while time.monotonic() < until:
            time.sleep(.12)
            new = win32gui.GetForegroundWindow()
            if (new == hwnd and len(points) > 1 and until - time.monotonic() < 1
                    and verified and (row.ClassName, row.Name) == verified
                    and points[1] in self._content_points(hwnd, row)):
                if self._click(hwnd, points.pop()):
                    self._note("card_retry")
            if new == hwnd or new in self.details or not self._owns(new):
                continue
            if new in opened and (not verified or opened[new].ClassName != "mmui::RecordDetailWindow"):
                continue
            window = self._windows().get(new)
            if not window:
                continue
            self._count_class("window", window)
            if (window.ClassName != "mmui::RecordDetailWindow" or
                    _compact(window.Name) not in (_compact(title), "聊天记录")):
                self._note("different_window")
                continue
            if new in opened:
                self.reused[new] = hwnd
                self._note("raised_detail")
            # A new detail window initially reports the pre-animation coordinates.
            time.sleep(.4)
            self._note("viewer")
            panel = self.ui._message_list(window)
            if panel is not None and self._owns(new):
                self.details.add(new)
                if new in self.reused and not self._rewind(new, panel):
                    self._note("rewind_blocked")
                    self._leave(new)
                    return None
                self.stats.setdefault("remaining_ms", round((self.deadline - time.monotonic()) * 1000))
                return new, panel
            self._leave(new)
            return None
        return None

    def _image(self, hwnd, row, folder):
        dl = self.downloader
        before = {window for window, _ in dl._preview_windows(recheck=False)}
        if hwnd not in self.details or before - self.previous_previews or not self._owns(hwnd):
            self._note("preview_busy")
            return None
        self.attempts += 1
        points = self._content_points(hwnd, row)
        bounds = row.BoundingRectangle
        position = (bounds.left, bounds.top, bounds.right, bounds.bottom)
        if not points or not self._is_image(row) or not self._click(hwnd, points[0]):
            self._note("invalid_point")
            return None
        self._note("photo_click")
        for round_idx in range(2):
            if round_idx > 0:
                wait_until = min(self.deadline, time.monotonic() + 0.6)
                while time.monotonic() < wait_until and not self.stop.is_set():
                    time.sleep(.1)
                if not self._owns(hwnd) or not self._is_image(row):
                    return None
                current = row.BoundingRectangle
                if position != (current.left, current.top, current.right, current.bottom):
                    return None
                if not self._click(hwnd, points[0]):
                    return None
                self._note("stale_reclick")
            fallback = points[-1] if len(points) == 2 else None
            until = min(self.deadline, time.monotonic() + 2)
            stale_round = False
            while time.monotonic() < until:
                time.sleep(.12)
                # Only a transition from the exact foreground record to a recognized
                # preview qualifies. An already-foreground preview is never a source.
                previews = [(h, ctrl) for h, ctrl in dl._preview_windows(recheck=False) if self._owns(h)]
                if (not previews and fallback and until - time.monotonic() < 1
                        and self._owns(hwnd) and self._is_image(row)):
                    current = row.BoundingRectangle
                    if position != (current.left, current.top, current.right, current.bottom):
                        return None
                    if self._click(hwnd, fallback):
                        self._note("photo_retry")
                    fallback = None
                for preview, control in previews:
                    if self._owns(preview):
                        reused = preview in before
                        if reused:
                            if len(before) != 1 or control.ProcessId != self.gui.pid or not self._is_image(row):
                                self._note("ambiguous_preview")
                                return None
                            self.reused[preview] = hwnd
                            self._note("raised_preview")
                            time.sleep(.32)
                            if not self._owns(preview):
                                self.reused.pop(preview, None)
                                return None
                        try:
                            self._note("preview")
                            self.stale_preview = False
                            path = self._save_preview(preview, control, folder)
                            if not path and reused and self.stale_preview:
                                wait_until = min(self.deadline, time.monotonic() + 1.0)
                                while time.monotonic() < wait_until and self._owns(preview):
                                    time.sleep(.1)
                                if self._owns(preview):
                                    self.stale_preview = False
                                    self._note("stale_retry")
                                    path = self._save_preview(preview, control, folder)
                            if path:
                                self._note("saved")
                                return path
                            if reused and self.stale_preview and round_idx == 0 and self.deadline - time.monotonic() > 4.0:
                                stale_round = True
                                break
                            self._note("save_failed")
                            return None
                        finally:
                            self._leave(preview)
                if stale_round:
                    break
            if not stale_round:
                return None
        return None

    def _save_dialog(self, preview, dialog):
        """WeChat 4.2 can place the file dialog beneath a Qt owner. Reject unrelated dialogs."""
        import win32con
        import win32gui
        if not self._owns(dialog) or win32gui.GetClassName(dialog) != "#32770":
            return False
        owner = dialog
        for _ in range(4):
            owner = win32gui.GetWindow(owner, win32con.GW_OWNER)
            if owner == preview:
                return True
            if not owner:
                break
        return False

    def _save_preview(self, preview, control, folder):
        import win32gui
        import uiautomation as auto
        dl = self.downloader
        wait_s = 0.3 if preview in self.reused else 1.5
        until = min(self.deadline, time.monotonic() + wait_s)
        button = None
        while time.monotonic() < until and self._owns(preview):
            button = dl._find_preview_button(control, ("保存", "Save"))
            if button is not None:
                break
            time.sleep(.1)
        if not self._owns(preview):
            return None
        if button is None:
            # Re-materialize the toolbar, but never accept another preview window.
            for hwnd, candidate in dl._preview_windows(recheck=True):
                if hwnd == preview:
                    button = dl._find_preview_button(candidate, ("保存", "Save"))
                    break
        if button is None or not self._owns(preview):
            self._note("no_save_button")
            return None
        r = button.BoundingRectangle
        point = ((r.left + r.right) // 2, (r.top + r.bottom) // 2)
        if r.right <= r.left or r.bottom <= r.top:
            self._note("hidden_button")
            return None
        # The window under the cursor can be a different Qt layer. Prefer
        # the verified button's own window. Never click through an overlay.
        if self._owns(preview, point):
            self.gui._input.real_click(*point)
        elif not self._local_input(preview, point):
            return None
        self._note("save_button")
        until = min(self.deadline, time.monotonic() + 2.6)
        retried = False
        while time.monotonic() < until:
            dialog = win32gui.GetForegroundWindow()
            if dialog != preview:
                if not self._save_dialog(preview, dialog):
                    self._note("different_dialog")
                    return None
                self._note("save_dialog")
                try:
                    return self._write_dialog(auto.ControlFromHandle(dialog), dialog, preview, folder)
                finally:
                    self._close(dialog)
            if not retried and until - time.monotonic() < 1.4 and self._owns(preview):
                retried = True
                try:
                    button.SetFocus()
                    if button.HasKeyboardFocus and self._owns(preview):
                        # Target Space only at the preview that owns the focused Save button.
                        win32gui.PostMessage(preview, 0x0100, 0x20, 0x390001)
                        win32gui.PostMessage(preview, 0x0101, 0x20, 0xC0390001)
                        self._note("save_focus")
                except Exception:
                    self._note("focus_unavailable")
            time.sleep(.08)
        self._note("no_dialog")
        return None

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
        if target.exists():
            return None
        try:
            value.SetValue(str(target))
        except Exception:
            if not self._save_dialog(preview, dialog):
                return None
            win32gui.SendMessage(field, 0x000C, 0, str(target))  # WM_SETTEXT
        if value.Value != str(target) or not self._save_dialog(preview, dialog):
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

    @staticmethod
    def _is_image(row):
        # RecordDetailWindow exposes sender and time alongside 图片. A quoted
        # message shares the refer class, so keep its older exact-name check.
        return ((row.ClassName == "mmui::ChatImageItemView" and "图片" in (row.Name or ""))
                or (row.ClassName == "mmui::ChatBubbleReferItemView" and _compact(row.Name) in ("图片", "[图片]")))

    def _read(self, hwnd, panel, rows, record, folder):
        """Walk only subrecords known to contain a requested image. Never follow links."""
        pending = set(record.paths) - self.accepted
        paths = [r.path for r in rows if r.path in pending and r.kind == "2" and record.images.get(r.path)]
        nested = [r for r in rows if r.children and any(p.startswith(r.path + ".") for p in pending)]
        seen = set()
        previous_photos = set()
        repeats = 0
        for page in range(34):
            if not paths and not nested:
                return
            if not self._owns(hwnd) or self.attempts >= MAX_ARCHIVE_IMAGES:
                return
            visible = [r for r in self._visible(panel) if r.ClassName != "mmui::ChatItemView"]
            signature = tuple((c.ClassName, c.Name, c.BoundingRectangle.top) for c in visible)
            if signature in seen:
                repeats += 1
                if repeats >= 2 or not self._page(hwnd, panel, -1):
                    self._note("record_end")
                    return
                continue
            seen.add(signature)
            repeats = 0
            photos = set()
            for index, row in enumerate(visible):
                if not self._owns(hwnd) or self.attempts >= MAX_ARCHIVE_IMAGES:
                    return
                self._count_class("entry", row)
                if "聊天记录" in (row.Name or ""):
                    self._count_class("embedded", row)
                if "图片" in (row.Name or ""):
                    self._count_class("picture", row)
                if paths and self._is_image(row):
                    if hasattr(row, "GetRuntimeId"):
                        runtime_id = tuple(row.GetRuntimeId() or ())
                        if runtime_id:
                            identity = (runtime_id, row.Name)
                            photos.add(identity)
                            if identity in previous_photos:
                                continue
                    self._note("photo")
                    self.expected_files = tuple(pair for key in paths for pair in record.images[key])
                    path = self._image(hwnd, row, folder)
                    if path:
                        yield tuple(paths), path
                        paths = [p for p in paths if p not in self.accepted]
                        if not paths and not nested:
                            return
                    continue
                sub = [r for r in nested if record_matches(row.ClassName, row.Name, r.title, r.desc)]
                # Inside the verified record WeChat can abbreviate a nested
                # card to "[聊天记录]". Only trust that label at its exact row.
                if (not sub and page == 0 and index < len(rows) and rows[index] in nested
                        and row.ClassName == "mmui::ChatBubbleItemView" and "聊天记录" in (row.Name or "")):
                    sub = [rows[index]]
                if len(sub) == 1:
                    self._note("nested")
                    child = self._open_record(hwnd, row, sub[0].title, sub[0].desc,
                                              verified=(row.ClassName, row.Name))
                    if child:
                        nested.remove(sub[0])
                        try:
                            yield from self._read(*child, sub[0].children, record, folder)
                        finally:
                            self._leave(child[0])
                        if not paths and not nested:
                            return
            previous_photos = photos
            if not self._page(hwnd, panel, -1):
                self._note("record_scroll_blocked")
                return

    def _count_class(self, name, row):
        kind = row.ClassName or ""
        if re.fullmatch(r"mmui::[A-Za-z]{1,50}", kind):
            self._note(name + ":" + kind[6:])
        else:
            self._note(name + ":other")

    @staticmethod
    def _abandoned(value, root):
        path = Path(value or "")
        match = re.fullmatch(r"image-([1-9][0-9]?)\.(?:jpe?g|png|gif|webp|bmp)", path.name)
        return bool(path.is_absolute() and path.parent.parent == root
                    and re.fullmatch(r"record-[a-z0-9_]{8}", path.parent.name)
                    and match and int(match[1]) <= MAX_ARCHIVE_IMAGES
                    and not path.parent.exists())

    def _check_previews(self, root):
        """Remember pre-existing windows. Cancel only our own expired private save target."""
        import win32gui
        import win32process
        import uiautomation as auto
        for hwnd, _ in self.downloader._preview_windows(recheck=False):
            self.previous_previews.add(hwnd)
            self._note("prior_preview")
            if not win32gui.IsWindow(hwnd) or win32process.GetWindowThreadProcessId(hwnd)[1] != self.gui.pid:
                continue
            dlg = win32gui.GetWindow(hwnd, 6)  # GW_ENABLEDPOPUP
            if (not dlg or dlg == hwnd or win32gui.GetWindow(dlg, 4) != hwnd
                    or win32gui.GetClassName(dlg) != "#32770"
                    or win32process.GetWindowThreadProcessId(dlg)[1] != self.gui.pid):
                continue
            edit = auto.ControlFromHandle(dlg).EditControl(AutomationId="1001", searchDepth=8)
            if (edit.Exists(.25) and win32gui.IsChild(dlg, edit.NativeWindowHandle)
                    and self._abandoned(edit.GetValuePattern().Value, root)):
                win32gui.PostMessage(dlg, 0x10, 0, 0)
                self._note("cancelled_private_picker")
                time.sleep(.25)
                self._close(hwnd)

    def _photo_title(self):
        """Retain one live control for this scan. Do not cache its name or share it across jobs."""
        try:
            from wechatauto.uia_driver import _clean_chat_name
            edit = self.ui._chat_input()
        except (ImportError, AttributeError):
            return self.ui.current_chat
        if edit is None:
            return self.ui.current_chat

        def read():
            try:
                return _clean_chat_name(edit.Name)
            except Exception:
                # A detached UIA element no longer authorizes another scroll.
                self._note("input_detached")
                return None

        return read

    def photo(self, source, folder):
        """Use the verified chat and picture control, never a screenshot of the latest sticker."""
        import win32api
        import win32gui
        if not self.title or idle_seconds() < 1 or self.stop.is_set():
            self._note("busy")
            return None
        self.ui = self.gui._get_uia()
        self._check_previews(folder.parent)
        hwnd = self.gui.main_hwnd
        if not self.ui.ensure_window(wake=False):
            self._note("window_unavailable")
            return None
        title = self._photo_title()
        if title() != self.title:
            if not self.ui.open_chat(self.title, section="群聊", retries=1):
                self._note("chat_unavailable")
                return None
            title = self._photo_title()
        if not self._owns(hwnd) or title() != self.title:
            self._note("wrong_chat")
            return None
        cursor = win32gui.GetCursorPos()
        scrolled = False
        try:
            self.ui.scroll_message_list_to_bottom(max_rounds=8)
            panel = self.ui._message_list()
            if panel is None:
                self._note("missing_panel")
                return None
            # A short burst can push a queued photo above the viewport. Never scroll
            # without an exact message binding, or keep paging after losing focus.
            for page in range(9):
                if not self._owns(hwnd) or title() != self.title:
                    self._note("wrong_chat")
                    return None
                visible = [r for r in self._visible(panel) if r.ClassName != "mmui::ChatItemView"]
                rows = [(r.ClassName, r.Name if r.ClassName == "mmui::ChatTextItemView" else "") for r in visible]
                photos = [i for i, row in enumerate(visible) if self._is_image(row)]
                self.stats["visible_max"] = max(len(photos), self.stats.get("visible_max", 0))
                index, wheel = locate_photo(rows, photos, source.index, self.anchors)
                if not self._owns(hwnd) or title() != self.title:
                    self._note("wrong_chat")
                    return None
                if index is not None:
                    if len(photos) <= source.index:
                        self._note("anchored_photo")
                    # Resolve the current input from the live tree before opening a preview,
                    # even if the original edit control still reports the expected name.
                    if self.ui.current_chat() != self.title or not self._owns(hwnd):
                        self._note("wrong_chat")
                        return None
                    self.stats["preview_budget_ms"] = round((self.deadline - time.monotonic()) * 1000)
                    break
                if not source.export_id or page == 8:
                    self._note("not_visible")
                    return None
                scrolled = True
                if wheel != 3:
                    self._note("aligned_pages")
                if not self._page(hwnd, panel, 1 if wheel > 0 else -1, abs(wheel)):
                    self._note("scroll_blocked")
                    return None
                self._note("pages")
            self.details.add(hwnd)
            self.expected_files = source.checks
            self.photo_source, self.photo_receipt = source, None
            saved = self._image(hwnd, visible[index], folder)
            if saved and saved.parent == folder and source.matches(saved, receipt=self.photo_receipt):
                self._note("verified_jpeg" if self.photo_receipt else "verified_original")
                return saved
            self._note("mismatch" if saved else "not_saved")
            return None
        finally:
            self.photo_source = self.photo_receipt = None
            self.details.discard(hwnd)
            if self._owns(hwnd) and title() == self.title and self.ui.current_chat() == self.title:
                if scrolled and self._owns(hwnd):
                    self.ui.scroll_message_list_to_bottom(max_rounds=8)
                if self._owns(hwnd) and title() == self.title:
                    win32api.SetCursorPos(cursor)

    def export(self, record, folder):
        import win32api
        import win32gui
        if not self.title or idle_seconds() < 2:
            self._note("busy")
            return
        self.ui = self.gui._get_uia()
        self._check_previews(folder.parent)
        hwnd = self.gui.main_hwnd
        if not self.ui.ensure_window(wake=False):
            return
        if self.ui.current_chat() != self.title:
            if not self.ui.open_chat(self.title, section="群聊" if self.group else None, retries=1):
                return
        if self.ui.current_chat() != self.title or not self._owns(hwnd):
            return
        self._note("conversation")
        panel = self.ui._message_list()
        if panel is None:
            self._note("missing_panel")
            return
        cursor = win32gui.GetCursorPos()
        scrolled = False
        try:
            seen = set()
            previous = 1
            steps = 6
            for _ in range(96):
                if not self._owns(hwnd) or self.ui.current_chat() != self.title:
                    return
                visible = [r for r in self._visible(panel) if r.ClassName != "mmui::ChatItemView"]
                rows = [(r.ClassName, r.Name) for r in visible]
                stamp = tuple(rows)
                if stamp in seen:
                    self._note("end_or_repeated")
                    if self.stats["end_or_repeated"] >= 4:
                        return
                    steps = 2
                seen.add(stamp)
                self._note("screens")
                for row, (kind, name) in zip(visible, rows):
                    self._count_class("row", row)
                    if "聊天记录" in _compact(name):
                        self._count_class("label", row)
                    if record.title and _compact(record.title) in _compact(name):
                        self._count_class("title", row)
                    if kind == "mmui::ChatTextItemView" and _compact(name) in self.anchors:
                        self._note("anchor")
                        offset = self.anchors[_compact(name)]
                        self.stats["min_offset"] = min(self.stats.get("min_offset", offset), offset)
                        self.stats["max_offset"] = max(self.stats.get("max_offset", offset), offset)
                index, direction = locate_record(rows, record, self.anchors, last=previous)
                if index is not None:
                    opened = self._open_record(hwnd, visible[index], record.title, record.preview,
                                               verified=rows[index])
                    if opened:
                        try:
                            yield from self._read(*opened, record.entries, record, folder)
                        finally:
                            self._leave(opened[0])
                    return
                if scrolled and previous != direction:
                    steps = max(1, steps // 2)
                    self._note("reverse")
                previous = direction
                if not self._page(hwnd, panel, direction, self._page_steps(rows, direction, steps)):
                    self._note("scroll_blocked")
                    return
                scrolled = True
        finally:
            if (not self.stop.is_set() and win32gui.GetForegroundWindow() == hwnd
                    and self.ui.current_chat() == self.title):
                if scrolled:
                    self.ui.scroll_message_list_to_bottom(max_rounds=16)
                win32api.SetCursorPos(cursor)


def record_check(folder, enabled, names, *, now=None, photo=False):
    """Consume a fresh, local, single-use operator request. No chat or gateway controls this."""
    path = folder / ("photo-check.json" if photo else "record-check.json")
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or _redirect(info) or info.st_size > 256:
            return None
        request = json.loads(path.read_text("utf8"))
        if not isinstance(request, dict) or set(request) != {"room", "serverId"}:
            return None
        sid = str(request["serverId"])
        if not re.fullmatch(r"[1-9]\d{0,19}", sid):
            return None
        path.unlink()
        if not 0 <= (time.time() if now is None else now) - info.st_mtime < 120:
            return None
        for room in enabled:
            if hashlib.sha256(room.encode()).hexdigest() == request["room"]:
                title = names.get(room)
                if title and list(names.values()).count(title) == 1:
                    return room, title, sid
    except (OSError, ValueError):
        pass
    return None
