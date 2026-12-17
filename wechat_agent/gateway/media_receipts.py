"""Authenticated two-step uploads. A completion can only update its own registered image."""
from __future__ import annotations

import base64
from contextlib import ExitStack
import math
import re
import time
import uuid

from wechat_agent.core.forward_media import MAX_BYTES
from wechat_agent.core.hooks import observe
from wechat_agent.observability import events
from wechat_agent.types import InboundEvent, Scope


def _bytes(encoded):
    if not isinstance(encoded, str) or not 0 < len(encoded) <= 4 * ((MAX_BYTES + 2) // 3):
        return None
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        return None
    if len(data) > MAX_BYTES:
        return None
    if data.startswith(b"\xff\xd8\xff"):
        return data, ".jpg", "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return data, ".png", "image/png"
    return None


def _find(conn, identity):
    return conn.execute(
        "SELECT m.media_id,m.created_at,d.state,d.expires_at,e.trace_id "
        "FROM normalized_messages m JOIN media_dependencies d ON m.event_id=d.event_id "
        "JOIN inbound_events e ON e.event_id=m.event_id AND e.account_id=m.account_id AND e.scope_id=m.scope_id "
        "JOIN scopes s ON s.scope_id=m.scope_id AND s.enabled=1 "
        "WHERE m.event_id=? AND m.account_id=? AND m.scope_id=? AND m.sender_id=? "
        "AND m.server_msg_id=? AND m.is_bot=0 AND m.msg_type='image'", identity,
    ).fetchone()


def _ack(row):
    return dict(ok=True, mediaId=row["media_id"], state=row["state"])


def receive_media(rt, body):
    def field(key):
        value = body.get(key)
        return value.strip() if type(value) is str and len(value) <= 512 else ""

    room, account, sender = field("conversationId"), field("accountId"), field("senderId")
    event, server, state = field("eventId"), field("serverMsgId"), field("state")
    if (not room.endswith("@chatroom") or body.get("isGroup") is not True or not account or not event
            or not sender or sender in (room, account) or state not in ("pending", "fetching", "ready", "failed")
            or field("rawMsgType") not in ("图片", "image") or body.get("ingestMode", "live") != "live"
            or (body.get("serverMsgId") and not re.fullmatch(r"-?[1-9][0-9]{0,19}", server))
            or (rt.sender_account and account != rt.sender_account)
            or not rt.is_group_enabled(room) or (rt.allowed_peers is not None and room not in rt.allowed_peers)):
        return {"ok": False}
    scope = Scope.make_id("group", room)
    if state == "pending":
        try:
            source = float(body.get("sourceTime") or 0)
        except (ValueError, TypeError, OverflowError):
            return {"ok": False}
        if not math.isfinite(source) or source < 0:
            return {"ok": False}
        # Synchronous metadata commit orders this receipt before the next incoming question.
        # Reconstruct the envelope. No mentions, arbitrary card XML, local paths or image bytes.
        rt.handle_event(InboundEvent(
            event, room, True, sender, field("senderName") or "群友", "[图片]",
            group_name=field("groupName"), account_id=account, server_msg_id=server, timestamp=time.time(),
            raw_msg_type="图片", source_time=source, pending_image=True,
        ))
    identity = event, account, scope, sender, server
    token = field("mediaId")
    # Check access before decoding. A unique file per attempt makes concurrent retries independent.
    with ExitStack() as discard:
        if state == "ready":
            with rt.db.read() as conn:
                row = _find(conn, identity)
            if not row or row["media_id"] != token:
                return {"ok": False}
            if row["state"] not in ("pending", "fetching"):
                return _ack(row)
            if row["expires_at"] > time.time():
                upload = _bytes(body.get("imageBase64"))
                if upload is None:
                    return {"ok": False}
                data, ext, mime = upload
                path = rt.config.media_dir / ("img_" + uuid.uuid4().hex + ext)
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("xb") as stream:
                        discard.callback(path.unlink, missing_ok=True)
                        stream.write(data)
                except OSError:
                    return {"ok": False, "error": "media_unavailable"}
            else:
                state = "expired"
        # The group may have been disabled or another attempt committed during the write.
        with rt.db.transaction() as conn:
            row = _find(conn, identity)
            if not row or (state != "pending" and row["media_id"] != token):
                return {"ok": False}
            if row["state"] not in ("pending", "fetching"):
                return _ack(row)
            if row["expires_at"] <= time.time():
                state = "expired"
            elif state in ("pending", row["state"]):
                return _ack(row)
            if state == "ready":
                conn.execute("UPDATE normalized_messages SET media_path=?,media_mime=? "
                             "WHERE event_id=? AND scope_id=? AND account_id=?",
                             (str(path), mime, event, scope, account))
                rt.db.after_commit(discard.pop_all)
            conn.execute("UPDATE media_dependencies SET state=? WHERE event_id=?", (state, event))
            rt.db.after_commit(rt.media_dependencies.notify)

    if state != "fetching":
        events.record(rt.telemetry, row["trace_id"], "media", name="image", started=row["created_at"],
                      duration=(time.time() - row["created_at"]) * 1000, status="ok" if state == "ready" else "failed",
                      reason="" if state == "ready" else "unavailable")
    if state == "ready":
        observe("media_jobs", rt.media_jobs.ingest, scope_id=scope, account_id=account, media_id=row["media_id"],
                local_path=str(path), mime=mime, caption=rt.config.auto_image_caption)
    return dict(ok=True, mediaId=row["media_id"], state=state)
