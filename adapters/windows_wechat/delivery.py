"""Portable delivery protocol and durable positive receipts. No GUI imports."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
from pathlib import Path


class DeliveryJournal:
    """Retain every unacknowledged command, plus a bounded history of completed ones."""

    def __init__(self, path: Path, limit: int = 2000):
        self.path = path
        self._mirror = None
        self.limit = limit
        self._lock = threading.RLock()
        try:
            data = json.loads(path.read_text("utf8"))
        except FileNotFoundError:
            data = []
        # Both older formats are valid. Fail closed on corrupt state instead
        # of starting an empty journal and overwriting pending receipts.
        if isinstance(data, list):
            data = {"delivered": data}
        if not isinstance(data, dict) or not isinstance(data.get("delivered"), list):
            raise ValueError("Invalid delivery journal")
        pending = data.get("pendingReceipts", [])
        meta = data.get("receiptAttempts", {})
        if not isinstance(pending, list) or not isinstance(meta, dict):
            raise ValueError("Invalid pending receipts")
        self._pending = {cid: self._ids(meta.get(cid)) for cid in pending if cid}
        self._history = dict.fromkeys(cid for cid in data["delivered"] if cid and cid not in self._pending)
        self._trim()

    @classmethod
    def for_account(cls, base, account, legacy):
        """A separate account root survives a package swap. Keep the old reader usable."""
        if not account:
            raise ValueError("Missing WeChat account")
        key = hashlib.sha256(account.encode("utf8")).hexdigest()
        marker = legacy.with_name("delivery-account")
        if marker.exists() and marker.read_text("ascii").strip() != key:
            raise ValueError("Delivery journal belongs to another account")
        current = cls(base / key / legacy.name)
        old = cls(legacy)
        for cid in old._history:
            if cid not in current._pending:
                current._history[cid] = None
        for cid, attempt in old._pending.items():
            current._pending.setdefault(cid, attempt)
            current._history.pop(cid, None)
        current._trim()
        current._mirror = legacy
        marker.parent.mkdir(parents=True, exist_ok=True)
        if not marker.exists():
            marker.write_text(key, encoding="ascii")
        current._persist_locked()
        return current

    @staticmethod
    def _ids(attempt):
        fields = {k: str(attempt[k]) for k in ("attemptId", "instanceId")
                  if isinstance(attempt, dict) and attempt.get(k)}
        sid = str(attempt.get("serverMsgId") or "") if isinstance(attempt, dict) else ""
        if re.fullmatch(r"[1-9][0-9]{0,19}", sid):
            fields["serverMsgId"] = sid
        return fields

    def _trim(self):
        while len(self._history) > self.limit:
            del self._history[next(iter(self._history))]

    def _persist_locked(self):
        self._write(self.path)
        if self._mirror is not None:
            self._write(self._mirror)

    def _write(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp")
        with temp.open("w", encoding="utf8") as f:
            json.dump({"delivered": [*self._history, *self._pending],
                       "pendingReceipts": list(self._pending),
                       "receiptAttempts": self._pending}, f)
            f.flush()
            os.fsync(f.fileno())
        temp.replace(path)

    def __len__(self):
        with self._lock:
            return len(self._pending) + len(self._history)

    def contains(self, command_id):
        with self._lock:
            return command_id in self._pending or command_id in self._history

    def remember(self, command_id, attempt=None):
        with self._lock:
            self._history.pop(command_id, None)
            self._pending.setdefault(command_id, self._ids(attempt))
            self._persist_locked()

    def queue_receipt(self, command_id):
        with self._lock:
            if command_id in self._history:
                self.remember(command_id)

    def mark_acknowledged(self, command_id):
        with self._lock:
            if command_id in self._pending:
                self._pending.pop(command_id)
                self._history[command_id] = None
                self._trim()
                self._persist_locked()

    def pending_receipts(self):
        with self._lock:
            return list(self._pending)

    def receipt(self, command_id):
        with self._lock:
            return {"commandId": command_id, "ok": True, **self._pending.get(command_id, {})}


def verified_forward_id(db, room, before, is_self, decode, *, wait_s=1.5):
    """Fail closed for absent or ambiguous records. This must never cause a resend."""
    until = time.monotonic() + wait_s
    try:
        while True:
            candidates = [row for row in db.get_messages(room, limit=16)
                          if int(row.get("sort_seq") or 0) > before and is_self(row)
                          and row.get("type") in ("文件/链接/卡片", "聊天记录")]
            if len(candidates) != 1:
                return ""
            item = candidates[0]
            lid = int(item.get("local_id") or 0)
            row = (db.get_message_row(room, lid) or {}) if lid else {}
            sid = str(row.get("server_id") or item.get("server_id") or "")
            xml = decode(row.get("content") or item.get("content") or "")
            if re.fullmatch(r"[1-9][0-9]{0,19}", sid):
                app = xml[xml.find("<appmsg"):] if "<appmsg" in xml else ""
                kind = re.search(r"<type>\s*(\d+)\s*</type>", app)
                if kind and (kind[1] == "19" or (kind[1] == "40" and "<realinnertype>19</realinnertype>" in app)):
                    return sid
                return ""
            if time.monotonic() >= until:
                return ""
            time.sleep(0.15)
    except Exception:
        return ""


def attempt_fields(command, instance):
    if not command.get("requiresBegin"):
        return {}
    return {"attemptId": command["attemptId"], "instanceId": instance}


def begin_delivery(command, journal, instance, request):
    command_id = command["id"]
    if journal.contains(command_id):
        journal.queue_receipt(command_id)
        return False
    fields = attempt_fields(command, instance)
    if not fields:
        return True  # The previous gateway uses the one-step protocol.
    result = request("POST", "/wechat/agent/begin", {"commandId": command_id, **fields}, timeout=10)
    return result.get("ok") is True


def submit_direct_text(gui, text, name, is_enabled):
    """Recheck just before entering the synchronous private-chat driver."""
    if not is_enabled(gui.main_hwnd):
        return {"status": "error", "message": "text_window_blocked"}
    return gui.send_msg(text, name, verify=True)


_OWN_UNSENT_DRAFTS: set[str] = set()


def submit_group_text(ui, text, matches, active, allowed, *, settle=lambda:time.sleep(0.25), gate=lambda:None):
    """One verified group input. No OCR fallback, no typing into a different window."""
    def normalize(value):
        return value.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n") if isinstance(value, str) else None

    def current():
        return allowed() and active() and matches((ui.current_chat() or "").strip())

    def focused():
        return current() and field.IsEnabled and not field.IsOffscreen and field.HasKeyboardFocus

    norm_text = normalize(text)
    wrote_own = False
    submitted = False
    try:
        if not ui or not allowed() or not ui.ensure_window(wake=False):
            return "text_input_missing"
        if not current():
            return "text_input_changed"
        field = ui._chat_input()
        if field is None or not field.IsEnabled or field.IsOffscreen or not norm_text:
            return "text_input_missing"
        if not field.HasKeyboardFocus:
            field.SetFocus()
            settle()
        if not focused():
            return "text_input_focus"
        prior = normalize(ui._read_edit_value(field))
        if prior is None:
            return "text_input_missing"
        overwrite_own = False
        if prior:
            if prior not in _OWN_UNSENT_DRAFTS:
                return "text_input_draft"
            overwrite_own = True
        if not focused():
            return "text_input_changed"
        ui._paste_into(field, text, clear=overwrite_own)
        wrote_own = True
        if overwrite_own:
            _OWN_UNSENT_DRAFTS.discard(prior)
        settle()
        if not focused():
            return "text_input_changed"
        seen = normalize(ui._read_edit_value(field))
        if seen == "" or (overwrite_own and seen == prior):
            # Clipboard delivery can fail even after the driver found the right edit.
            # Use the edit's own API only when the field is still verified and empty (or holds our own stale draft).
            if not focused():
                return "text_input_changed"
            try:
                field.GetValuePattern().SetValue(text)
                wrote_own = True
            except Exception:
                return "text_input_empty"
            settle()
            seen = normalize(ui._read_edit_value(field))
        if not seen:
            return "text_input_empty"
        if seen != norm_text:
            return "text_input_changed"
        gate()
        if (not focused() or normalize(ui._read_edit_value(field)) != norm_text
                or not active() or not allowed()):
            return "text_input_changed"
        submitted = True
        _OWN_UNSENT_DRAFTS.discard(norm_text)
        field.SendKeys("{Enter}", waitTime=0.05)
        return "submitted"
    except Exception:
        return "group_msg_unverified" if submitted else "text_input_missing"
    finally:
        if wrote_own and not submitted and norm_text:
            if len(_OWN_UNSENT_DRAFTS) >= 32:
                _OWN_UNSENT_DRAFTS.clear()
            _OWN_UNSENT_DRAFTS.add(norm_text)


def allow_direct_fallback(response):
    """Only staging and selection errors are provably before the final send."""
    if not isinstance(response, dict) or response.get("status") != "error":
        return False
    code = str(response.get("message") or "").split(":", 1)[0]
    return code.startswith(("staging_", "multiselect_")) or code in {
        "bundle_too_small_for_merge", "uia_window_unavailable", "merge_forward_btn_not_found",
        "forward_picker_not_opened", "forward_target_not_found",
    }


def login_state(classes):
    main = "mmui::MainWindow" in classes
    login = "mmui::LoginWindow" in classes
    if main == login:
        return "unknown"
    return "online" if main else "offline"


def window_facts(windows, is_enabled):
    """Read the main window's enabled flag without opening a chat or reading titles."""
    classes = []
    main = []
    for control in windows:
        name = control.ClassName
        classes.append(name)
        if name == "mmui::MainWindow":
            main.append(control)
    login = login_state(classes)
    if login == "online" and len(main) == 1:
        try:
            handle = main[0].NativeWindowHandle
            if handle:
                return login, "enabled" if is_enabled(handle) else "blocked"
        except Exception:
            # The main window can be recreated between enumeration and inspection.
            pass
    return login, "unknown"


def system_free_mib(usage=shutil.disk_usage):
    root = os.environ.get("SystemRoot")
    if root:
        try:
            return usage(root).free // (1024 * 1024)
        except OSError:
            pass
    return None


def build_id(folder):
    """Fingerprint the exact runtime files once, before any subsequent upgrade."""
    digest = hashlib.sha256()
    for name in ("adapter.py", "delivery.py", "voice.py", "managed.py"):
        path = folder / name
        if path.is_file():
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()[:16]


class UpdateHandoff:
    """Pass only update facts through the existing heartbeat. No network updater."""
    def __init__(self, host, inbound, journal, stop):
        self.host = host
        self.inbound = inbound
        self.journal = journal
        self.stop = stop
        self.confirming = False
        self.deferred = False

    def _busy(self):
        with self.inbound.mutex:
            return bool(self.inbound.unfinished_tasks) or bool(self.journal.pending_receipts())

    def fields(self):
        fields = self.host.fields(busy=self._busy())
        if self.deferred:
            fields["updateDeferred"] = True
        return fields

    def apply(self, reply):
        self.confirming = self.host.trial
        if self.host.on_heartbeat(reply, busy=self._busy()):
            self.stop.set()
            return
        # A message may arrive while waiting for the gateway. Tell it to
        # resume the old sender even if that message is already processed.
        offer = reply.get("adapterUpdate")
        if isinstance(offer, dict) and reply.get("ok") is True and reply.get("protocolCompatible") is True:
            self.deferred = offer.get("action") == "switch" and not self.host.trial

    def wait_time(self, default):
        return 3 if self.host.trial or self.confirming or self.deferred else default
