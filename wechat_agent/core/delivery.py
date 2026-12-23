"""Lease and receipt state transitions. A lease by itself is never proof of delivery."""
from __future__ import annotations

import json
import time
import uuid
from typing import Any

from wechat_agent.core.forward_media import bind_receipt
from wechat_agent.core import sticker_delivery, voice_delivery
from wechat_agent.observability.events import delivered
from wechat_agent.core.preprocess import resolve_safe_media_path
from wechat_agent.core.adapter_status import sender_blocked

MAX_ATTEMPTS = 3
RETRY_WINDOW_S = 900
OWNER_TTL_S = 60
_ALLOWED = "(? IS NULL OR conversation_id IN (SELECT value FROM json_each(?)))"


def _peers(allowed):
    raw = None if allowed is None else json.dumps(list(allowed))
    return raw, raw


def _retry_status(row, now):
    if row["attempts"] >= MAX_ATTEMPTS or now - row["created_at"] >= RETRY_WINDOW_S:
        return "failed"
    return "pending"


def _failure_status(row, error, now):
    if (error.endswith(("_uncertain", "_unverified")) or "数据库未确认" in error
            or "已尝试发送但结果未确认" in error
            or (row["kind"] in ("image_batch", "forward_bundle") and not error.endswith("before_submit"))):
        return "uncertain"
    if (row["kind"] == "voice" or error.startswith("managed_")
            or error in {"conversation_not_whitelisted", "outside_voice_test", "text_input_draft",
                         "text_window_blocked", "text_input_changed", "text_input_retries_exhausted"}):
        return "failed"
    return _retry_status(row, now)


def _lease_seconds(config, kind):
    return max(float(config.command_lease_s), 210 if kind in ("video", "forward_bundle", "voice") else 1)


def _claim_owner(conn, instance_id, now):
    # The old adapter cannot provide an instance id. Never let it compete
    # with a live two-phase sender. The process mutex still covers old clients.
    row = conn.execute("SELECT value,updated_at FROM kv_state WHERE key='delivery:owner'").fetchone()
    if row and now - row["updated_at"] < OWNER_TTL_S:
        if row["value"] != instance_id:
            return False
        if now - row["updated_at"] < 10:
            return True
    if instance_id:
        conn.execute("INSERT OR REPLACE INTO kv_state(key,value,updated_at) VALUES('delivery:owner',?,?)",
                     (instance_id, now))
    return True


def _cancel_disabled_output(conn, row, now, db, speech):
    if (row and (row["kind"] == "voice" or row["command_id"].startswith(("voice-note-", "sticker-note-")))
            and row["conversation_id"].endswith("@chatroom")
            and not conn.execute("SELECT 1 FROM scopes WHERE scope_type='group' AND conversation_id=? AND enabled=1",
                                 (row["conversation_id"],)).fetchone()):
        conn.execute("UPDATE outbound_commands SET status='cancelled',last_error='group_disabled_while_queued',"
                     "lease_until=0,updated_at=? WHERE command_id=?", (now, row["command_id"]))
        if row["kind"] == "voice":
            db.after_commit(lambda: speech.cleanup(row["media_file"]))
        return True
    return False


_UNDELIVERED_PREFIX = "[系统记录：本条回复因微信端发送失败未能送达群内，群友未看到] "


def _reconcile_failed_bot_reply(conn, row):
    if conn.execute("SELECT 1 FROM sticker_deliveries WHERE command_id=? LIMIT 1", (row["command_id"],)).fetchone():
        return
    trace_id = str(row["trace_id"] or "")
    if trace_id:
        if conn.execute(
            "SELECT 1 FROM outbound_commands WHERE trace_id=? AND status != 'failed' LIMIT 1",
            (trace_id,),
        ).fetchone():
            return
        nm = conn.execute(
            """
            SELECT n.id, n.scope_id, n.event_id
            FROM normalized_messages n
            JOIN outbound_commands o ON n.outbound_command_id = o.command_id
            WHERE (n.outbound_command_id = ? OR o.trace_id = ?) AND n.is_bot = 1
            LIMIT 1
            """,
            (row["command_id"], trace_id),
        ).fetchone()
    else:
        nm = conn.execute(
            "SELECT id, scope_id, event_id FROM normalized_messages WHERE outbound_command_id=? AND is_bot=1 LIMIT 1",
            (row["command_id"],),
        ).fetchone()
    if not nm:
        return
    scope_id, bot_event_id = str(nm["scope_id"]), str(nm["event_id"])
    conn.execute("DELETE FROM normalized_messages WHERE id=?", (nm["id"],))
    conn.execute(
        "DELETE FROM group_messages WHERE scope_id=? AND event_id=? AND is_bot=1",
        (scope_id, bot_event_id),
    )
    if bot_event_id.startswith("bot:"):
        orig_event = bot_event_id[4:]
        turn = conn.execute(
            "SELECT id, messages_json FROM turns WHERE scope_id=? AND turn_id=?",
            (scope_id, "turn-" + orig_event),
        ).fetchone()
        if turn:
            try:
                msgs = json.loads(turn["messages_json"])
            except (TypeError, ValueError):
                msgs = None
            if isinstance(msgs, list):
                changed = False
                for m in reversed(msgs):
                    if (
                        isinstance(m, dict)
                        and m.get("role") == "assistant"
                        and isinstance(m.get("content"), str)
                        and m["content"]
                    ):
                        if not m["content"].startswith(_UNDELIVERED_PREFIX):
                            m["content"] = _UNDELIVERED_PREFIX + m["content"]
                            changed = True
                        break
                if changed:
                    conn.execute(
                        "UPDATE turns SET messages_json=? WHERE id=?",
                        (json.dumps(msgs, ensure_ascii=False), turn["id"]),
                    )


def _reconcile(conn, row, status, now, db, telemetry, *, converted=False):
    if row["kind"] != "voice":
        queued = sticker_delivery.reconcile(conn, row, status, now)
        if not queued and status == "failed":
            _reconcile_failed_bot_reply(conn, row)
        return queued
    queued = voice_delivery.reconcile(conn, row, status, now, converted=converted)
    if queued:
        notice = dict(trace_id=row["trace_id"], kind="text", command_id="voice-note-" + row["command_id"])
        delivered(db, telemetry, notice, "enqueue", status="queued")
    return queued


def _recover(conn, now, peers, db, telemetry):
    rows = conn.execute(
        "SELECT * FROM outbound_commands WHERE ((status='inflight' AND lease_until<=?) "
        "OR (status='pending' AND attempts>0 AND (attempts>=? OR created_at<=?)) "
        # A dialog can block the very first lease. Do not replay hours of group chat after recovery.
        # Reminders have their own queue IDs and must still be delivered.
        "OR (status='pending' AND attempts=0 AND created_at<=? AND kind='text' "
        "AND conversation_id LIKE '%@chatroom' AND command_id GLOB 'wechat-*')) AND " + _ALLOWED,
        (now, MAX_ATTEMPTS, now - RETRY_WINDOW_S, now - RETRY_WINDOW_S, *peers),
    ).fetchall()
    clean = []
    reclaimed = 0
    for row in rows:
        if row["status"] == "inflight" and row["delivery_started"]:
            status, reason = "uncertain", "delivery_unconfirmed"
        elif row["status"] == "pending" and not row["attempts"]:
            status, reason = "failed", "group_reply_expired"
        else:
            status = _retry_status(row, now)
            reason = "retry_limit" if status == "failed" else "expired_before_submit"
        conn.execute("UPDATE outbound_commands SET status=?,lease_until=0,last_error=?,updated_at=? "
                     "WHERE command_id=?", (status, reason, now, row["command_id"]))
        _reconcile(conn, row, status, now, db, telemetry)
        delivered(db, telemetry, row, "expire", status=status, reason=reason, attempt=row["attempt_id"])
        if status == "pending":
            reclaimed += 1
        elif row["kind"] == "voice":
            clean.append(row["media_file"])
    return reclaimed, clean


class DeliveryQueue:
    def __init__(self, db, config, speech):
        self.db, self.config, self.speech = db, config, speech
        self.telemetry = None

    def recover(self, allowed):
        with self.db.transaction() as conn:
            count, clean = _recover(conn, time.time(), _peers(allowed), self.db, self.telemetry)
        for manifest in clean:
            self.speech.cleanup(manifest)
        return count

    def lease(self, allowed, instance_id="") -> dict[str, Any] | None:
        peers = _peers(allowed)
        with self.db.transaction() as conn:
            now = time.time()
            if sender_blocked(conn, instance_id, now) or not _claim_owner(conn, instance_id, now):
                return None
            _, clean = _recover(conn, now, peers, self.db, self.telemetry)
            while True:
                row = conn.execute("SELECT * FROM outbound_commands WHERE status='pending' AND " + _ALLOWED +
                                   " ORDER BY created_at,rowid LIMIT 1", peers).fetchone()
                if not _cancel_disabled_output(conn, row, now, self.db, self.speech):
                    break
            if row:
                attempt = uuid.uuid4().hex
                # Legacy clients may submit immediately. Updated clients must
                # win begin() before touching WeChat, even after a lost GET.
                lease = _lease_seconds(self.config, "prepare" if instance_id else row["kind"])
                conn.execute("UPDATE outbound_commands SET status='inflight',attempts=attempts+1,lease_until=?,"
                             "updated_at=?,attempt_id=?,instance_id=?,delivery_started=? WHERE command_id=?",
                             (now + lease, now, attempt, instance_id, int(not instance_id), row["command_id"]))
                delivered(self.db, self.telemetry, row, "lease", attempt=attempt,
                          count=row["attempts"] + 1, status="inflight",
                          duration=(now - row["updated_at"]) * 1000)
        for manifest in clean:
            self.speech.cleanup(manifest)
        if not row:
            return None
        payload: dict[str, Any] = {
            "id": row["command_id"], "createdAt": row["created_at"],
            "conversationId": row["conversation_id"], "kind": row["kind"], "text": row["text"],
            "mediaUrl": row["media_url"], "mediaFile": row["media_file"],
            "attemptId": attempt, "requiresBegin": bool(instance_id),
        }
        raw_addr = row["addressing_json"] if "addressing_json" in row.keys() else ""
        if raw_addr:
            try:
                parsed_addr = json.loads(raw_addr)
                if isinstance(parsed_addr, dict) and parsed_addr:
                    payload["addressing"] = parsed_addr
            except (TypeError, ValueError):
                pass
        return payload

    def begin(self, allowed, command_id, attempt_id, instance_id):
        if not command_id or not attempt_id or not instance_id:
            return False
        with self.db.transaction() as conn:
            now = time.time()
            row = conn.execute(
                "SELECT * FROM outbound_commands WHERE command_id=? AND status='inflight' AND "
                "attempt_id=? AND instance_id=? AND delivery_started=0 AND lease_until>? AND " + _ALLOWED,
                (command_id, attempt_id, instance_id, now, *_peers(allowed)),
            ).fetchone()
            if (not row or sender_blocked(conn, instance_id, now) or not _claim_owner(conn, instance_id, now)
                    or _cancel_disabled_output(conn, row, now, self.db, self.speech)):
                return False
            conn.execute("UPDATE outbound_commands SET delivery_started=1,lease_until=?,updated_at=? "
                         "WHERE command_id=?", (now + _lease_seconds(self.config, row["kind"]), now, command_id))
            delivered(self.db, self.telemetry, row, "begin", attempt=attempt_id, status="inflight",
                      duration=(now - row["updated_at"]) * 1000)
            return True

    def acknowledge(self, allowed, command_id, *, ok, error, attempt_id, instance_id, server_msg_id=""):
        """Return (recognized, requeued). A durable positive receipt wins over late failures."""
        with self.db.transaction() as conn:
            now = time.time()
            row = conn.execute("SELECT * FROM outbound_commands WHERE command_id=? AND " + _ALLOWED,
                               (command_id, *_peers(allowed))).fetchone()
            if row is None:
                return False, False
            if ok and server_msg_id:
                bind_receipt(conn, row, server_msg_id, attempt_id, instance_id)
            if row["status"] == "sent":
                return True, False
            if ok:
                status = "sent"
                error = (row["last_error"] if row["last_error"] in
                         ("voice_synthesis_failed", "managed_voice_before_submit") else "")
            else:
                if (row["status"] != "inflight" or row["instance_id"] != instance_id
                        or ((instance_id or attempt_id) and row["attempt_id"] != attempt_id)):
                    return True, False
                if row["kind"] == "text" and error.startswith("发送失败：多次重试未完成（最后一次卡在：输入框没定位到"):
                    error = "text_input_retries_exhausted"
                if error == "managed_voice_before_submit" and row["kind"] != "voice":
                    return True, False
                if (error == "managed_voice_before_submit" and now - row["created_at"] < 30
                        and row["attempts"] < MAX_ATTEMPTS):
                    conn.execute("UPDATE outbound_commands SET kind='text',media_url='',media_file='' "
                                 "WHERE command_id=?", (command_id,))
                    conn.execute("UPDATE normalized_messages SET msg_type='text' WHERE outbound_command_id=?",
                                 (command_id,))
                    status = "pending"
                else:
                    status = _failure_status(row, error, now)
            conn.execute("UPDATE outbound_commands SET status=?,lease_until=0,last_error=?,updated_at=? "
                         "WHERE command_id=?", (status, error[:500], now, command_id))
            notice_queued = _reconcile(
                conn, row, status, now, self.db, self.telemetry,
                converted=status == "pending" and error == "managed_voice_before_submit",
            )
            late = ok and (row["status"] != "inflight" or (attempt_id and attempt_id != row["attempt_id"]))
            delivered(self.db, self.telemetry, row, "receipt", attempt=attempt_id or row["attempt_id"],
                      status=status, reason="late_ack" if late else error,
                      duration=0 if late else (now - row["updated_at"]) * 1000)
        if row["kind"] == "voice":
            self.speech.cleanup(row["media_file"])
        if ok and row["kind"] in ("video", "forward_bundle"):
            self._cleanup_video(row)
        return True, status == "pending" or notice_queued

    def _cleanup_video(self, row):
        items = [{"kind": "video", "mediaUrl": row["media_url"]}]
        if row["kind"] == "forward_bundle":
            try:
                items = json.loads(row["text"])["items"]
            except (KeyError, TypeError, ValueError):
                return
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict) or item.get("kind") != "video":
                continue
            url = str(item.get("mediaUrl") or "")
            if not url.startswith("/wechat/agent/media/"):
                continue
            name = url.removeprefix("/wechat/agent/media/")
            if name and "/" not in name and "\\" not in name and ".." not in name:
                target = resolve_safe_media_path(self.config.media_dir, str(self.config.media_dir / name))
                if target is not None:
                    try:
                        target.unlink(missing_ok=True)
                    except OSError:
                        pass
