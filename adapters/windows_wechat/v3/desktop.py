"""One foreground group. Native UI and message history have separate responsibilities."""
from __future__ import annotations

import logging
import re
import time
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from wechat_agent.v3.contracts import Rejected, identifier, native_media
from wechat_agent.v3.delivery.device import Confirmation, Payload
from wechat_agent.v3.media import audio, video
from wechat_agent.v3.media.library import inspect_bytes

from ..delivery import submit_group_text
from ..voice import RecordingUnresolved
from . import composer, documents, records
from .inbound import check_account, sequence
from .messages import numeric, source_key


def _matches(title, name):
    if not name:
        return False
    return name == title or bool(re.fullmatch(
        re.escape(name) + r"\s*(?:\([0-9]+\)|（[0-9]+）)", title,
    ))


def _own(row, account):
    sender = str(row.get("sender_username") or "")
    if sender and not sender.isdecimal():
        return sender == account
    return row.get("is_self") is True or str(row.get("sender_id")) == "2"


def _matches_payload(row, payload):
    if payload.document:
        return documents.confirmed(row, payload.document)
    if payload.video:
        return row.get("type") == "视频"
    if payload.wav:
        if row.get("type") != "语音":
            return False
        duration = re.search(r"""\bvoicelength\s*=\s*["'](\d{1,8})["']""", records.content(row.get("content")))
        expected = (len(payload.wav)-44) * 1000 // (audio.RATE*2)
        return not duration or abs(int(duration[1]) - expected) <= 2000
    if payload.png:
        return row.get("type") == "图片"
    if row.get("type") != "文本" or not payload.text:
        return False
    body = composer.body_text(row, payload.scope.account)
    return bool(body) and composer._normalize(body) == composer._normalize(payload.text)


def _slot(row):
    return row.get("shard"), numeric(row.get("local_id")), row.get("create_time")


def _checksum(path, limit):
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise Rejected("invalid_file")
    value = sha256()
    with path.open("rb") as file:
        while chunk := file.read(1 << 20):
            limit -= len(chunk)
            if limit < 0:
                raise Rejected("invalid_file")
            value.update(chunk)
    return value.hexdigest()


class Desktop:
    """Only a scheduled directory turn may change chats. Never wake a window or clear a draft."""

    def __init__(self, chat, gui, scope, title, *, active, gate, settle=None, timeout=5, play_voice=None, controls=None):
        if scope.kind != "group" or identifier(title).strip() != title or title.endswith("@chatroom"):
            raise Rejected("named_group_required")
        self.chat, self.gui, self.scope, self.title = chat, gui, scope, title
        self.active, self.gate = active, gate
        self.settle = settle or (lambda: time.sleep(0.25))
        self.timeout = timeout
        self.play_voice = play_voice
        self.controls = controls
        self.address_enabled = controls is not None
        self.video_enabled = self.file_enabled = False
        self.original_enabled = False
        self.staging_chat = ""
        self.recording_unresolved = False
        self.receipt_code = ""

    def _focused(self):
        return self.active(self.gui.main_hwnd) is True

    def _target(self, current):
        if not _matches(current, self.title):
            return "wrong_window"
        groups = self.chat.get_groups()
        bound = [g for g in groups if g.get("username") == self.scope.peer]
        if len(bound) != 1 or bound[0].get("name") != self.title:
            return "wrong_target"
        if any(_matches(current, (g.get("name") or "").strip())
               for g in groups if g.get("username") != self.scope.peer):
            return "ambiguous_title"
        return "ready"

    def state(self, *, check_draft=True, switch=False):
        if self.recording_unresolved:
            return "input_unavailable"
        try:
            check_account(self.chat, self.scope)
            if not self._focused():
                return "unfocused"
            ui = self.gui._get_uia()
            if not ui or not ui.ensure_window(wake=False):
                return "window_unavailable"
            current = (ui.current_chat() or "").strip()
            change = switch and not _matches(current, self.title)
            if change and not current:
                return "wrong_window"
            state = self._target(self.title if change else current)
            if state != "ready":
                return state
            field = ui._chat_input()
            if field is None or not field.IsEnabled or field.IsOffscreen:
                return "input_unavailable"
            if check_draft or switch:
                value = ui._read_edit_value(field)
                if not isinstance(value, str):
                    return "input_unavailable"
                if value.rstrip("\r\n"):
                    return "draft"
            if not self._focused() or (ui.current_chat() or "").strip() != current:
                return "wrong_window"
            check_account(self.chat, self.scope)
            if change:
                # Group-only UIA search, once. A successful click is not proof of the target.
                if not ui.open_chat(self.title, section="群聊", retries=1):
                    return "switch_failed"
                self.settle()
                return self.state()
            return "ready"
        except Rejected as exc:
            return str(exc)
        except Exception:  # noqa: BLE001 - Normalize errors from desktop integrations.
            return "desktop_unavailable"

    def ready(self):
        return self.state() == "ready"

    def _before(self):
        rows = self.chat.get_messages(self.scope.peer, limit=32)
        if rows is None:
            raise Rejected("history_unavailable")
        seen, unresolved = set(), set()
        for row in rows:
            server = numeric(row.get("server_id"))
            if not server and _own(row, self.scope.account):
                full = records.native_row(self.chat, self.scope, row)
                server = numeric(full.get("server_id")) if full else ""
                if not server:
                    unresolved.add(_slot(row))
            if server:
                seen.add(server)
        return max((sequence(r) for r in rows), default=0), seen, unresolved

    def _uncertain(self, code):
        self.receipt_code = code
        logging.getLogger(__name__).warning("wechat_receipt %s", code)

    def _confirm(self, payload, before, *, expected=None, card=None):
        high, seen, unresolved = before
        until = time.monotonic() + self.timeout
        candidate, observed, reason = None, "", "no_native_row"
        while True:
            check_account(self.chat, self.scope)
            recent = self.chat.get_messages(self.scope.peer, limit=32)
            if recent is None or len(recent) >= 32 and min(map(sequence, recent)) > high:
                return self._uncertain("history_unavailable")
            candidates = [r for r in recent if sequence(r) > high and _own(r, self.scope.account)]
            if len(candidates) > 1:
                return self._uncertain("ambiguous_candidates")
            if candidates:
                row = candidates[0]
                slot = _slot(row)
                if slot in unresolved or candidate is not None and candidate != slot:
                    return self._uncertain("ambiguous_candidates")
                candidate = slot
                if (expected or card or payload.document or not numeric(row.get("server_id"))
                        or not _matches_payload(row, payload)) and (
                    full := records.native_row(self.chat, self.scope, row)
                ):
                    if full.get("sender_username") and not _own(full, self.scope.account):
                        return self._uncertain("wrong_sender")
                    row = {**row, **{k: full[k] for k in ("server_id", "content", "msgsource", "source")
                                    if k in full and full[k] is not None}}
                server = numeric(row.get("server_id"))
                if server and (server in seen or observed and server != observed):
                    return self._uncertain("native_id_conflict")
                observed = server or observed
                proof = expected.verify(row, self.scope.account) if expected and server else None
                matches = card(row) if card else proof if expected else _matches_payload(row, payload)
                if server and matches:
                    check_account(self.chat, self.scope)
                    self.receipt_code = "confirmed"
                    return Confirmation(source_key(server), address=proof, native=native_media(payload.order) if card else None)
                reason = "native_id_pending" if not server else "payload_mismatch"
                if server and row.get("type") == "文本":
                    reason = "text_mismatch" if records.content(row.get("content")) else "body_decode_failed"
            left = until - time.monotonic()
            if left <= 0:
                return self._uncertain(reason)
            time.sleep(min(.15, left))

    def _file(self, payload, path, send, expected, limit):
        self.gate()
        before = self._before()
        def version():
            info = path.lstat()
            return info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns

        snapshot = version()
        if _checksum(path, limit) != expected or not self.ready() or version() != snapshot:
            return None
        reply = send(str(path), who=None, verify=False)
        if isinstance(reply, dict) and str(reply.get("status")).lower() in ("success", "ok", "成功"):
            return self._confirm(payload, before)
        return None

    def _document(self, payload):
        path = payload.document
        if (not self.file_enabled or path.is_symlink() or not path.is_file() or payload.video or payload.png or payload.wav or payload.text
                or path.name != "output." + documents.extension(path.name) or not payload.document_sha256
                or not 0 < path.stat().st_size <= documents.MAX_BYTES or not documents.plausible(path)):
            return None
        return self._file(payload, path, self.gui.send_file, payload.document_sha256, documents.MAX_BYTES)

    def _video(self, payload):
        path = payload.video
        if (not self.video_enabled or payload.wav or payload.text or payload.png or path.name != "clip.mp4"
                or path.is_symlink() or not path.is_file() or not 16 <= path.stat().st_size <= video.MAX_SIZE):
            return None
        expected = payload.video_sha256 or _checksum(path, video.MAX_SIZE)
        return self._file(payload, path, self.gui.send_file, expected, video.MAX_SIZE)

    def _image(self, payload, *, suffix="png"):
        with TemporaryDirectory(prefix="wechat-v3-") as folder:
            path = Path(folder) / ("report." + suffix)
            path.write_bytes(payload.png)
            return self._file(payload, path, self.gui.send_image, sha256(payload.png).hexdigest(), len(payload.png))

    def _voice(self, payload):
        if not self.play_voice or payload.text or payload.png:
            return None
        clip = audio.normalize(payload.wav)
        self.gate()
        before = self._before()
        ui = self.gui._get_uia()
        title = ui.current_chat()
        if not self.ready() or not _matches(title, self.title) or ui.current_chat() != title:
            return None
        try:
            if self.play_voice(ui, title, clip) is True:
                return self._confirm(payload, before)
        except RecordingUnresolved:
            self.recording_unresolved = True
        return None

    def submit(self, payload: Payload):
        self.receipt_code = ""
        if payload.scope != self.scope or not self.ready():
            return None
        try:
            if payload.order or payload.originals:
                if (not self.original_enabled or not payload.order or payload.address or payload.document
                        or payload.wav or payload.png or len(payload.originals) != payload.order.count("image")
                        or bool(payload.text) != ("text" in payload.order) or bool(payload.video) != ("video" in payload.order)):
                    return None
                proof = native_media(payload.order)
                if len(payload.order) > 1:
                    from .staging import forward
                    return forward(self, payload)
                raw, = payload.originals
                suffix = image_extension(raw)
                receipt = self._image(replace(payload, originals=(), order=(), png=raw), suffix=suffix)
                return Confirmation(receipt.source, native=proof) if receipt else None
            if payload.address is not None:
                return composer.submit(self, payload) if self.address_enabled else None
            if payload.document:
                return self._document(payload)
            if payload.video:
                return self._video(payload)
            if payload.wav:
                return self._voice(payload)
            if payload.png:
                return self._image(payload)
            before = None

            def last_check():
                nonlocal before
                self.gate()
                before = self._before()
                if self.state(check_draft=False) != "ready":
                    raise Rejected("target_changed")

            ui = self.gui._get_uia()
            result = submit_group_text(
                ui, payload.text, lambda current: _matches(current, self.title), self._focused,
                lambda: bool(check_account(self.chat, self.scope)), gate=last_check, settle=self.settle,
            )
            if result == "submitted" and before is not None:
                return self._confirm(payload, before)
        except Exception:  # noqa: BLE001 - Submission may already have reached the client.
            return None
        return None


def image_extension(raw):
    mime, _ = inspect_bytes(raw)
    suffix = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}.get(mime)
    if not suffix:
        raise Rejected("invalid_image")
    return suffix
