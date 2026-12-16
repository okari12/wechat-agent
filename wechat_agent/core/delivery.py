"""Lease and receipt state transitions. A lease by itself is never proof of delivery."""
from __future__ import annotations

import json
import time
import uuid
from typing import Any

from wechat_agent.core.forward_media import bind_receipt
from wechat_agent.core.preprocess import resolve_safe_media_path
from wechat_agent.core.adapter_status import claims_paused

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
            or (row["kind"] in ("image_batch", "forward_bundle") and not error.endswith("before_submit"))):
        return "uncertain"
    if (row["kind"] == "voice" or error.startswith("managed_")
            or error in {"conversation_not_whitelisted", "outside_voice_test"}):
        return "failed"
    return _retry_status(row, now)


STICKER_DELIVERY_KEY_PREFIX = "sticker_delivery:"
_PENDING_CLAIM_REPLACEMENTS = (
    ("已附带发送", "准备发送"),
    ("已经发送", "正在发送"),
    ("已经送达", "等待发送结果确认"),
    ("已发送", "正在发送"),
    ("已送达", "等待发送结果确认"),
    ("发送成功", "正在发送"),
    ("发送完成", "正在发送"),
)
_SUCCESS_CLAIMS = tuple(old for old, _ in _PENDING_CLAIM_REPLACEMENTS)
_STICKER_FAILURE_TEXT = "表情包发送失败，未能发出。"


def sticker_delivery_key(command_id: str) -> str:
    return f"{STICKER_DELIVERY_KEY_PREFIX}{command_id}"


def has_success_claim(text: str) -> bool:
    return any(token in (text or "") for token in _SUCCESS_CLAIMS)


def neutralize_success_claims(text: str) -> str:
    for old, new in _PENDING_CLAIM_REPLACEMENTS:
        text = text.replace(old, new)
    return text


def save_sticker_delivery_meta(conn, command_id: str, meta: dict[str, Any]) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO kv_state(key,value,updated_at) VALUES(?,?,?)",
        (sticker_delivery_key(command_id), json.dumps(meta, ensure_ascii=False),
         float(meta.get("recorded_at") or time.time())),
    )


def _rewrite_failed_sticker_messages(messages, meta: dict[str, Any]) -> bool:
    changed = False
    target_id = str(meta.get("sticker_id") or "")
    target_file = str(meta.get("file") or "")
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "tool":
            try:
                payload = json.loads(str(message.get("content") or ""))
            except (TypeError, ValueError):
                continue
            data = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(data, dict):
                continue
            matched = (target_id and str(data.get("sticker_id") or "") == target_id) or (
                not target_id and target_file and str(data.get("file") or "") == target_file
            )
            if not matched:
                continue
            if not payload.get("ok"):
                continue
            payload["ok"] = False
            payload["summary"] = _STICKER_FAILURE_TEXT
            payload["error"] = "sticker_delivery_failed"
            data["delivered"] = False
            data["delivery_status"] = "failed"
            message["content"] = json.dumps(payload, ensure_ascii=False)
            changed = True
        elif role == "assistant":
            content = message.get("content")
            if isinstance(content, str) and (has_success_claim(content) or "正在发送" in content):
                message["content"] = _STICKER_FAILURE_TEXT
                changed = True
    return changed


def _mark_failed_sticker_history(conn, meta: dict[str, Any]) -> None:
    scope_id = str(meta.get("scope_id") or "")
    event_id = str(meta.get("event_id") or "")
    if not scope_id or not event_id:
        return
    bot_event_id = f"bot:{event_id}"
    planned_content = _STICKER_FAILURE_TEXT
    rows = conn.execute(
        "SELECT id, msg_type, content FROM normalized_messages WHERE scope_id = ? AND event_id = ?",
        (scope_id, bot_event_id),
    ).fetchall()
    for row in rows:
        if str(row["msg_type"]) == "image" and not str(row["content"] or "").strip():
            conn.execute("DELETE FROM normalized_messages WHERE id = ?", (row["id"],))
            continue
        old = str(row["content"] or "").strip()
        if old and not has_success_claim(old) and "正在发送" not in old:
            planned_content = f"{old}（{_STICKER_FAILURE_TEXT}）"
        else:
            planned_content = _STICKER_FAILURE_TEXT
        conn.execute(
            "UPDATE normalized_messages SET msg_type = 'text', content = ?, media_id = '', "
            "media_path = '', media_mime = '', media_summary = '' WHERE id = ?",
            (planned_content, row["id"]),
        )
    conn.execute(
        "UPDATE group_messages SET content = ? WHERE scope_id = ? AND event_id = ?",
        (planned_content, scope_id, bot_event_id),
    )
    turn = conn.execute(
        "SELECT id, messages_json FROM turns WHERE scope_id = ? AND turn_id = ?",
        (scope_id, f"turn-{event_id}"),
    ).fetchone()
    if turn is None:
        return
    try:
        messages = json.loads(turn["messages_json"])
    except (TypeError, ValueError):
        return
    if isinstance(messages, list) and _rewrite_failed_sticker_messages(messages, meta):
        conn.execute(
            "UPDATE turns SET messages_json = ? WHERE id = ?",
            (json.dumps(messages, ensure_ascii=False), turn["id"]),
        )


def _reconcile_sticker_delivery(conn, command_id: str, status: str, now: float) -> None:
    key = sticker_delivery_key(command_id)
    row = conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
    if row is None:
        return
    try:
        meta = json.loads(row["value"])
    except (TypeError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    sticker_id = str(meta.get("sticker_id") or "")
    scope_id = str(meta.get("scope_id") or "")
    if status == "sent":
        if sticker_id and scope_id:
            conn.execute(
                "UPDATE sticker_usage SET last_used_at = ? WHERE sticker_id = ? AND scope_id = ?",
                (now, sticker_id, scope_id),
            )
        conn.execute("DELETE FROM kv_state WHERE key = ?", (key,))
        return
    if status not in ("failed", "uncertain"):
        return
    if sticker_id and scope_id:
        previous_count = int(meta.get("previous_count") or 0)
        if previous_count > 0:
            conn.execute(
                "UPDATE sticker_usage SET usage_count = ?, last_used_at = ? "
                "WHERE sticker_id = ? AND scope_id = ?",
                (previous_count, float(meta.get("previous_last_used_at") or 0.0),
                 sticker_id, scope_id),
            )
        else:
            conn.execute(
                "DELETE FROM sticker_usage WHERE sticker_id = ? AND scope_id = ?",
                (sticker_id, scope_id),
            )
    _mark_failed_sticker_history(conn, meta)
    conn.execute("DELETE FROM kv_state WHERE key = ?", (key,))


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


def _recover(conn, now, peers):
    rows = conn.execute(
        "SELECT * FROM outbound_commands WHERE ((status='inflight' AND lease_until<=?) "
        "OR (status='pending' AND attempts>0 AND (attempts>=? OR created_at<=?))) AND " + _ALLOWED,
        (now, MAX_ATTEMPTS, now - RETRY_WINDOW_S, *peers),
    ).fetchall()
    clean = []
    reclaimed = 0
    for row in rows:
        if row["status"] == "inflight" and row["delivery_started"]:
            status, reason = "uncertain", "delivery_unconfirmed"
        else:
            status = _retry_status(row, now)
            reason = "retry_limit" if status == "failed" else "expired_before_submit"
        conn.execute("UPDATE outbound_commands SET status=?,lease_until=0,last_error=?,updated_at=? "
                     "WHERE command_id=?", (status, reason, now, row["command_id"]))
        _reconcile_sticker_delivery(conn, row["command_id"], status, now)
        if status == "pending":
            reclaimed += 1
        elif row["kind"] == "voice":
            clean.append(row["media_file"])
    return reclaimed, clean


class DeliveryQueue:
    def __init__(self, db, config, speech):
        self.db, self.config, self.speech = db, config, speech

    def recover(self, allowed):
        with self.db.transaction() as conn:
            count, clean = _recover(conn, time.time(), _peers(allowed))
        for manifest in clean:
            self.speech.cleanup(manifest)
        return count

    def lease(self, allowed, instance_id="") -> dict[str, Any] | None:
        peers = _peers(allowed)
        with self.db.transaction() as conn:
            now = time.time()
            if claims_paused(conn, now) or not _claim_owner(conn, instance_id, now):
                return None
            _, clean = _recover(conn, now, peers)
            row = conn.execute("SELECT * FROM outbound_commands WHERE status='pending' AND " + _ALLOWED +
                               " ORDER BY created_at,rowid LIMIT 1", peers).fetchone()
            if row:
                attempt = uuid.uuid4().hex
                # Legacy clients may submit immediately. Updated clients must
                # win begin() before touching WeChat, even after a lost GET.
                lease = _lease_seconds(self.config, "prepare" if instance_id else row["kind"])
                conn.execute("UPDATE outbound_commands SET status='inflight',attempts=attempts+1,lease_until=?,"
                             "updated_at=?,attempt_id=?,instance_id=?,delivery_started=? WHERE command_id=?",
                             (now + lease, now, attempt, instance_id, int(not instance_id), row["command_id"]))
        for manifest in clean:
            self.speech.cleanup(manifest)
        if not row:
            return None
        return {"id": row["command_id"], "createdAt": row["created_at"],
                "conversationId": row["conversation_id"], "kind": row["kind"], "text": row["text"],
                "mediaUrl": row["media_url"], "mediaFile": row["media_file"],
                "attemptId": attempt, "requiresBegin": bool(instance_id)}

    def begin(self, allowed, command_id, attempt_id, instance_id):
        if not command_id or not attempt_id or not instance_id:
            return False
        with self.db.transaction() as conn:
            now = time.time()
            row = conn.execute(
                "SELECT kind FROM outbound_commands WHERE command_id=? AND status='inflight' AND "
                "attempt_id=? AND instance_id=? AND delivery_started=0 AND lease_until>? AND " + _ALLOWED,
                (command_id, attempt_id, instance_id, now, *_peers(allowed)),
            ).fetchone()
            if not row or not _claim_owner(conn, instance_id, now):
                return False
            conn.execute("UPDATE outbound_commands SET delivery_started=1,lease_until=?,updated_at=? "
                         "WHERE command_id=?", (now + _lease_seconds(self.config, row["kind"]), now, command_id))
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
            _reconcile_sticker_delivery(conn, command_id, status, now)
        if row["kind"] == "voice":
            self.speech.cleanup(row["media_file"])
        if ok and row["kind"] in ("video", "forward_bundle"):
            self._cleanup_video(row)
        return True, status == "pending"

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
