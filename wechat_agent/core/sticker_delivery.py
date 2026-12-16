"""Tie each sticker reservation, delivery fact and warning to one outbox row."""
from __future__ import annotations

import json
import re
from dataclasses import replace

from wechat_agent.tools.stickers import record_sticker_usage_in_tx
from wechat_agent.types import OutboundItem

# Limit the fallback to standalone claims and clauses about a sticker. Never
# replace a substring in a user's quotation, tracking update or unrelated answer.
_CLAIM = re.compile(
    r"(^|[，。！？、,\n!?]\s*)(?:(?:我|这|那|给你|[一两三]个|[一两三]张){0,3}表情(?:包)?都?)?"
    r"(?:我)?(?:(?:已经?|给你)?发(?:送)?(?:出去|过去|出)?[了啦]|已经?(?:发出|发送|送达|附带发送)|发送成功|发送完成)"
    r"(?=$|[，。！？、,\n!?~～])"
)
_PENDING = "表情正在发送"
_MESSAGES = {
    "sent": "表情包发送已确认",
    "failed": "表情包发送失败，未能发出",
    "uncertain": "表情包发送状态未确认",
    "disabled": "本群已关闭表情包，未发送",
}


def _pending(text):
    return _CLAIM.sub(lambda m: m[1] + _PENDING, text)


def pending_reply(result, items):
    """Preserve other assistant content, including multi-part replies."""
    if not any(item.sticker for item in items):
        return result, items
    items = tuple(replace(i, text=_pending(i.text)) if i.kind == "text" else i for i in items)
    messages = tuple(
        dict(m, content=_pending(m["content"]))
        if m.get("role") == "assistant" and isinstance(m.get("content"), str) else m
        for m in result.turn_messages
    )
    return replace(result, final_text=_pending(result.final_text), outbound_items=items,
                   turn_messages=messages), items


def permitted(rt, scope, actor, *, source):
    spec = rt.registry.get("send_sticker")
    if spec is None:
        return False
    with rt.registry.execution(spec, scope=scope, actor=actor, source=source, db=rt.db, args={}) as (current, _):
        return current is not None


def command_items(rt, scope, actor, items):
    if not any(i.sticker for i in items) or permitted(rt, scope, actor, source="command"):
        return items, ""
    kept = tuple(i for i in items if not i.sticker)
    notice = _MESSAGES["disabled"]
    return (*kept, OutboundItem(text=notice)), notice


def before_commit(rt, scope, actor, result, items):
    refs = [item.sticker for item in items if item.sticker]
    if not refs or permitted(rt, scope, actor, source="llm"):
        return result, items
    notice = _MESSAGES["disabled"]

    def correct(text):
        return _pending(text).replace(_PENDING, notice)

    kept = [replace(i, text=correct(i.text)) if i.kind == "text" else i for i in items if not i.sticker]
    messages = []
    for msg in result.turn_messages:
        if msg.get("role") == "assistant" and isinstance(msg.get("content"), str):
            msg = dict(msg, content=correct(msg["content"]))
        elif msg.get("role") == "tool":
            msg = dict(msg)
            for ref in refs:
                _tool_result(msg, {"call_id": ref.call_id, "sticker_id": ref.sticker_id}, "disabled")
        messages.append(msg)
    final = correct(result.final_text)
    if not any(i.kind == "text" and notice in i.text for i in kept):
        kept.append(OutboundItem(text=notice))
        messages.append({"role": "assistant", "content": notice})
        final = (final + "\n" + notice).strip()
    return replace(result, final_text=final, outbound_items=tuple(kept), turn_messages=tuple(messages)), tuple(kept)


def reserve(conn, command_id, ref, now):
    _, previous = record_sticker_usage_in_tx(conn, ref.sticker_id, ref.scope_id, now)
    conn.execute(
        "INSERT INTO sticker_deliveries(command_id,scope_id,event_id,sticker_id,call_id,tag,previous_used_at)"
        " VALUES(?,?,?,?,?,?,?)",
        (command_id, ref.scope_id, ref.event_id, ref.sticker_id, ref.call_id, ref.tag, previous),
    )


def _settle_usage(conn, row, meta, status, now):
    key = (meta["sticker_id"], meta["scope_id"])
    if status == "sent":
        if row["status"] == "failed":
            # A late positive receipt overrides a failed attempt exactly once.
            if conn.execute("SELECT 1 FROM sticker_index WHERE sticker_id=?", key[:1]).fetchone():
                record_sticker_usage_in_tx(conn, *key, now)
        else:
            conn.execute("UPDATE sticker_usage SET last_used_at=max(last_used_at,?) "
                         "WHERE sticker_id=? AND scope_id=?", (now, *key))
    elif status == "failed":
        # Preserve later reservations. An uncertain submission still occupies its slot.
        conn.execute("UPDATE sticker_usage SET usage_count=usage_count-1,"
                     " last_used_at=CASE WHEN last_used_at=? THEN ? ELSE last_used_at END"
                     " WHERE sticker_id=? AND scope_id=?",
                     (row["created_at"], meta["previous_used_at"], *key))
        conn.execute("DELETE FROM sticker_usage WHERE sticker_id=? AND scope_id=? AND usage_count<=0", key)


def _tool_result(message, meta, status):
    if not meta["call_id"] or message.get("tool_call_id") != meta["call_id"]:
        return
    try:
        result = json.loads(message.get("content", ""))
    except (TypeError, ValueError):
        return
    if not isinstance(result, dict) or not isinstance(result.get("data"), dict):
        return
    data = result["data"]
    if data.get("sticker_id") != meta["sticker_id"]:
        return
    data["delivery_status"] = status
    result.update(ok=status == "sent", summary=_MESSAGES[status])
    if status == "sent":
        result.pop("error", None)
    else:
        result["error"] = "sticker_delivery_" + status
    message["content"] = json.dumps(result, ensure_ascii=False)


def _history(conn, meta, status):
    scope, event = meta["scope_id"], meta["event_id"]
    if not event:
        return
    siblings = conn.execute(
        "SELECT c.status FROM sticker_deliveries d JOIN outbound_commands c USING(command_id) "
        "WHERE d.scope_id=? AND d.event_id=?", (scope, event)
    ).fetchall()
    states = {r[0] for r in siblings}
    # One tool result per attachment. Only the overall result may change
    # the assistant's delivery clause or clear an image from group history.
    overall = status
    if states & {"pending", "inflight"}:
        overall = ""
    elif len(states) > 1:
        overall = "partial" if "sent" in states else "uncertain"
    text = _MESSAGES.get(overall, "表情包部分发送已确认")

    def resolved(original):
        if not overall:
            return original
        for clause in (_PENDING, *_MESSAGES.values(), "表情包部分发送已确认"):
            if clause in original:
                return original.replace(clause, text)
        return original

    if overall:
        params = (scope, "bot:" + event)
        row = conn.execute("SELECT id,msg_type,content FROM normalized_messages WHERE scope_id=? AND event_id=? "
                           "AND is_bot=1", params).fetchone()
        if row:
            content = resolved(row["content"] or "")
            if overall == "failed" and row["msg_type"] == "image" and not content:
                conn.execute("DELETE FROM normalized_messages WHERE id=?", (row["id"],))
            elif overall in ("failed", "uncertain"):
                if text not in content:
                    content = (content + "\n" + text).strip()
                conn.execute("UPDATE normalized_messages SET content=?,msg_type='text',media_id='',media_path='',"
                             "media_mime='',media_summary='' WHERE id=?", (content, row["id"]))
            elif content != row["content"]:
                conn.execute("UPDATE normalized_messages SET content=? WHERE id=?", (content, row["id"]))
            if content:
                conn.execute("UPDATE group_messages SET content=? WHERE scope_id=? AND event_id=? AND is_bot=1",
                             (content, *params))

    turn = conn.execute("SELECT id,messages_json FROM turns WHERE scope_id=? AND turn_id=?",
                        (scope, "turn-" + event)).fetchone()
    if not turn:
        return
    try:
        messages = json.loads(turn["messages_json"])
    except (TypeError, ValueError):
        return
    if not isinstance(messages, list):
        return
    for m in messages:
        if not isinstance(m, dict):
            continue
        if m.get("role") == "tool":
            _tool_result(m, meta, status)
        if m.get("role") == "assistant" and isinstance(m.get("content"), str):
            m["content"] = resolved(m["content"])
    conn.execute("UPDATE turns SET messages_json=? WHERE id=?", (json.dumps(messages, ensure_ascii=False), turn["id"]))


def reconcile(conn, row, status, now):
    """Run inside the outbox transaction. A warning is never another sticker."""
    if row["kind"] != "image" or status not in _MESSAGES:
        return False
    meta = conn.execute(
        "SELECT d.*,s.enabled,s.scope_type FROM sticker_deliveries d JOIN scopes s USING(scope_id) "
        "WHERE d.command_id=? AND s.conversation_id=?", (row["command_id"], row["conversation_id"]),
    ).fetchone()
    if not meta:
        return False
    _settle_usage(conn, row, meta, status, now)
    _history(conn, meta, status)
    notice = "sticker-note-" + row["command_id"]
    if status == "sent":
        if row["status"] in ("failed", "uncertain"):
            conn.execute("UPDATE outbound_commands SET status='cancelled',last_error='late_ack',updated_at=? "
                         "WHERE command_id=? AND status='pending' AND attempts=0", (now, notice))
        return False
    # A mood-only reaction was unsolicited. Do not follow it with an error message.
    if not meta["tag"] and not meta["call_id"]:
        return False
    if meta["scope_type"] == "group" and not meta["enabled"]:
        return False
    label = f"「{meta['tag']}」" if meta["tag"] else ""
    suffix = "，请先核对再决定是否重试。" if status == "uncertain" else "，稍后可重试。"
    conn.execute("INSERT INTO outbound_commands(command_id,conversation_id,text,created_at,updated_at) "
                 "VALUES(?,?,?,?,?)", (notice, row["conversation_id"], label + _MESSAGES[status] + suffix, now, now))
    conn.execute("INSERT INTO outbound_senders(command_id,account_id,nickname,persona) "
                 "SELECT ?,account_id,nickname,persona FROM outbound_senders WHERE command_id=?",
                 (notice, row["command_id"]))
    return True
