"""One approved filehelper transfer. The only receipt is a new card in the bound group."""
from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager, suppress
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

from wechat_agent.v3.contracts import Rejected, Scope
from wechat_agent.v3.delivery.device import BeforeSend
from wechat_agent.v3.media import video

from ..delivery import submit_group_text
from ..managed import _app_message, _record_xml
from . import composer, forward_ui, records
from .desktop import _checksum, _matches, _own, _slot, image_extension
from .inbound import check_account, sequence
from .messages import numeric

HELPER = "文件传输助手"
TYPES = {"text": "文本", "image": "图片", "video": "视频"}
CARD_KINDS = {"1": "text", "2": "image", "4": "video"}


def uploaded(raw):
    if not raw or "<!" in raw.replace("<![CDATA[", ""):
        return False
    try:
        root = ET.fromstring(raw)
        node = root if root.tag == "videomsg" else root.find("videomsg")
        if node is None or not node.get("cdnvideourl", "").strip():
            return False
        size, offset = node.get("length"), node.get("offset")
        return (size is None and offset is None or size is not None and int(size) > 0
                and (offset is None or int(size) <= int(offset)))
    except (ValueError, ET.ParseError):
        return False


def card_matches(row, payload, ids):
    """Verify the inner record, not the localized title or a flattened '[video]' placeholder."""
    if row.get("type") not in ("文件/链接/卡片", "聊天记录", "卡片", 49, "49"):
        return False
    raw = composer.body_text(row, payload.scope.account)
    if not raw or "<!" in raw.replace("<![CDATA[", ""):
        return False
    app = _app_message(raw)
    if app is None or "19" not in (app.findtext("type"), app.findtext("realinnertype")):
        return False
    info = _record_xml(app.find("recorditem"))
    lists = info.findall("datalist") if info is not None else []
    if len(lists) != 1 or lists[0].get("count") not in (None, str(len(ids))):
        return False
    rows = lists[0].findall("dataitem")
    if len(rows) != len(ids) or tuple(CARD_KINDS.get(r.get("datatype")) for r in rows) != payload.order:
        return False
    for item, server in zip(rows, ids):
        source = item.findtext("svrid") or item.findtext("sourceMsgId")
        if source and source != server:
            return False
        if item.get("datatype") == "1":
            text = item.findtext("datadesc") or item.findtext("datatitle") or ""
            if composer._normalize(text) != composer._normalize(payload.text):
                return False
    return True


class Transfer:
    def __init__(self, desktop, payload):
        self.desktop, self.payload = desktop, payload
        self.chat, self.gui = desktop.chat, desktop.gui
        self.ui = self.gui._get_uia()
        self.helper = Scope(desktop.scope.account, "dm", "filehelper")
        self.deadline = time.monotonic() + 165
        self.last_check = 0
        self._guard_lock = threading.Lock()
        self._revoked = False
        self.opened = False
        self.target_sent = False
        self.ids = []
        self.slots = []

    def _ping_guard(self):
        with self._guard_lock:
            if self._revoked:
                return False
            try:
                ok = bool(self.payload.staging_guard())
            except Exception:  # noqa: BLE001 - Preserve revocation state on transient HTTP errors.
                self._revoked = True
                raise
            if not ok:
                self._revoked = True
            self.last_check = time.monotonic()
            return ok

    @contextmanager
    def keepalive(self, interval=10.0):
        """Renew staging lease while blocking native sends/merges run."""
        stop = threading.Event()

        def worker():
            while not stop.wait(interval):
                if time.monotonic() >= self.deadline:
                    return
                try:
                    if not self._ping_guard():
                        return
                except Exception as exc:  # noqa: BLE001
                    logging.getLogger(__name__).warning("wechat_staging_keepalive %s: %s", type(exc).__name__, exc)
                    return

        thread = threading.Thread(target=worker, daemon=True, name="v3-staging-keepalive")
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=1.0)

    def guard(self, *, force=False):
        check_account(self.chat, self.desktop.scope)
        now = time.monotonic()
        if now >= self.deadline:
            raise Rejected("staging_timeout")
        if self._revoked:
            raise Rejected("staging_revoked")
        if force or not self.last_check or now - self.last_check >= 6:
            if not self._ping_guard():
                raise Rejected("staging_revoked")
        if self.desktop._target(self.desktop.title) != "ready":
            raise Rejected("ambiguous_title")

    def _target(self, title):
        if title != HELPER or any(_matches(HELPER, g.get("name")) for g in self.chat.get_groups()):
            return "wrong_target"
        return "ready"

    def ready(self):
        self.guard()
        return self.clean()

    def clean(self):
        check_account(self.chat, self.desktop.scope)
        if not self.desktop._focused() or self._target(self.ui.current_chat()) != "ready":
            return False
        field = self.ui._chat_input()
        if field is None or field.IsOffscreen or not field.IsEnabled:
            return False
        value = self.ui._read_edit_value(field)
        return isinstance(value, str) and not value.rstrip("\r\n")

    def history(self):
        rows = self.chat.get_messages(self.helper.peer, limit=32)
        if rows is None:
            raise Rejected("history_unavailable")
        return sorted(rows, key=sequence)

    def start(self):
        self.guard(force=True)
        if self._target(HELPER) != "ready" or self.desktop.title in (HELPER, "filehelper"):
            raise Rejected("ambiguous_title")
        # Don't let a same-name contact redirect either the private staging or the final send.
        lookup = getattr(self.chat, "search_contact", None)
        if lookup:
            for name, peer in ((HELPER, self.helper.peer), (self.desktop.title, self.desktop.scope.peer)):
                for row in lookup(name) or ():
                    if name in (row.get("nickname"), row.get("remark"), row.get("name")) and row.get("username") != peer:
                        raise Rejected("ambiguous_title")
        if not self.desktop.ready() or not self.ui.open_chat(HELPER, retries=1):
            raise Rejected("staging_unavailable")
        self.opened = True
        self.desktop.settle()
        if not self.ready():
            raise Rejected("staging_changed")
        rows = self.history()
        self.high = max(map(sequence, rows), default=0)
        self.existing = {_slot(r) for r in rows}
        self.old_ids = {numeric(r.get("server_id") or (records.native_row(self.chat, self.helper, r) or {}).get("server_id"))
                        for r in rows}

    def tail(self, *, pending=False):
        """An exact contiguous prefix of observed native slots is required at each side effect."""
        self.guard()
        rows = self.history()
        if len(rows) == 32 and sequence(rows[0]) > self.high:
            raise Rejected("history_gap")
        new = [r for r in rows if sequence(r) > self.high]
        slots = [_slot(r) for r in new]
        count = len(self.ids)
        if (slots[:count] != self.slots or len(slots) > count + int(pending)
                or self.existing.intersection(slots) or len(slots) != len(set(slots))
                or any(not _own(r, self.helper.account) for r in new)
                or len({sequence(r) for r in new}) != len(new)):
            raise Rejected("staging_changed")
        for index, row in enumerate(new):
            raw = records.native_row(self.chat, self.helper, row)
            sid = numeric(raw.get("server_id")) if raw else ""
            if index < count and sid != self.ids[index]:
                raise Rejected("staging_changed")
            if not sid:
                return False
            if raw.get("sender_username") and not _own(raw, self.helper.account):
                raise Rejected("staging_mismatch")
            kind = self.payload.order[index]
            body = composer.body_text(raw, self.helper.account)
            if row.get("type") != TYPES[kind] or sid in self.old_ids:
                raise Rejected("staging_mismatch")
            if kind == "text" and composer._normalize(body) != composer._normalize(self.payload.text):
                raise Rejected("staging_text")
            if kind == "video" and not uploaded(body):
                if index < count:
                    raise Rejected("staging_video")
                return False
            if index == count:
                if sid in self.ids:
                    raise Rejected("staging_duplicate")
                self.ids.append(sid)
                self.slots.append(slots[index])
        return len(self.ids) == count + int(pending)

    def stage(self, kind, data, folder):
        # send_image/send_file already invoke wechatauto's own rhythm gate; only gate raw UIA text once.
        if kind == "text":
            self.desktop.gate()
        self.guard(force=True)
        if not self.ready() or not self.tail():
            raise Rejected("staging_changed")
        if kind == "text":
            result = submit_group_text(self.ui, data, lambda c: self._target(c) == "ready", self.desktop._focused,
                                       self.tail, settle=self.desktop.settle)
            if result != "submitted":
                raise Rejected("staging_text")
        else:
            if kind == "video":
                path, send, limit = data, self.gui.send_file, video.MAX_SIZE
                sha = self.payload.checksums()[len(self.ids)]
            else:
                path, send, limit = folder / f"image-{len(self.ids)}.{image_extension(data)}", self.gui.send_image, len(data)
                path.write_bytes(data)
                sha = sha256(data).hexdigest()
            if not sha or _checksum(path, limit) != sha or not self.tail() or not self.ready():
                raise Rejected("staging_asset")
            sent = send(str(path), who=None, verify=False)
            if not isinstance(sent, dict) or str(sent.get("status")).lower() not in ("success", "ok", "成功"):
                raise Rejected("staging_send")
        end = time.monotonic() + (90 if kind == "video" else 10)
        while not self.tail(pending=True):
            if time.monotonic() >= end:
                raise Rejected("staging_upload")
            time.sleep(.35)

    def before_forward(self):
        self.guard(force=True)
        if len(self.ids) != len(self.payload.order) or not self.tail():
            raise Rejected("staging_changed")
        return self.desktop._before()

    def _has_draft(self):
        field = self.ui._chat_input()
        if field is None or field.IsOffscreen or not field.IsEnabled:
            return False
        value = self.ui._read_edit_value(field)
        return not isinstance(value, str) or bool(value.rstrip("\r\n"))

    def restore(self):
        if (self.opened and self.desktop._focused()
                and self._target(self.ui.current_chat()) == "ready"
                and not self._has_draft()
                and self.desktop._target(self.desktop.title) == "ready"):
            self.ui.open_chat(self.desktop.title, section="群聊", retries=1)
            self.desktop.settle()


_PRE_SEND_FALLBACK = frozenset({"staging_selection", "staging_scroll"})


def forward(desktop, payload):
    if (desktop.staging_chat != HELPER or not payload.staging_guard or not desktop.controls
            or payload.video and not desktop.video_enabled):
        return None
    transfer = Transfer(desktop, payload)
    try:
        with TemporaryDirectory(prefix="wechat-v3-bundle-") as folder:
            transfer.start()
            with transfer.keepalive():
                for kind, data in payload.ordered():
                    transfer.stage(kind, data, Path(folder))
                before = forward_ui.merge(transfer)
            return desktop._confirm(payload, before, card=lambda row: card_matches(row, payload, transfer.ids))
    except Rejected as exc:
        code = str(exc)
        desktop._uncertain(code if code in {
            "staging_timeout", "staging_revoked", "staging_unavailable", "staging_changed",
            "staging_mismatch", "staging_text", "staging_video", "staging_duplicate", "staging_asset",
            "staging_send", "staging_upload", "staging_selection", "staging_scroll", "ambiguous_title",
        } else "staging_interrupted")
        if not transfer.target_sent and code in _PRE_SEND_FALLBACK:
            return BeforeSend(code)
        return None
    except Exception as exc:  # noqa: BLE001 - A driver failure after begin is not proof of no send.
        logging.getLogger(__name__).warning("wechat_staging_error %s: %s", type(exc).__name__, exc)
        return desktop._uncertain("staging_unavailable")
    finally:
        with suppress(Exception):
            transfer.restore()
