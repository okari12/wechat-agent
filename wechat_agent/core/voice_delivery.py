"""Voice delivery facts and honest pending/failure wording."""
from __future__ import annotations

import json
import re
from dataclasses import replace

from wechat_agent.types import OutboundItem

_PENDING = "语音正在发送，等待确认"
_MESSAGES = {
    "sent": "语音发送已确认",
    "failed": "语音发送失败，未能发出",
    "uncertain": "语音发送状态未确认",
}
_UNAVAILABLE = "当前无法发送语音"
_INABILITY = re.compile(
    r"(?:无法|不能|没法|不支持|发不了|不可用|未配置|关闭).{0,8}语音|"
    r"语音.{0,8}(?:无法|不能|不支持|不可用|未配置|关闭)"
)
_CLAIM = re.compile(
    r"(?<!无法)(?<!不能)(?<!没法)(?<!不支持)(?<!不会)(?<!不)(?<!别)(?<!不要)"
    r"(?:已经?|成功|刚刚?|这就|马上)(?:成功)?(?:给你|给大家)?(?:发送|发|发出|送出|送达)"
    r"(?:了|啦|过去|出去)?(?:一?[条个段句])?(?:的)?语音(?:给?你|给大家)?(?:了|啦)?"
    r"|语音(?:已经?|成功)(?:发送|发出|送出|送达)(?:了|啦|成功)?(?:给?你)?"
    r"|语音(?:发送|发出|送出|送达)(?:成功|完成|了|啦)"
    r"|(?:发送|发|送达|送出)语音(?:成功|完成)(?:了|啦)?"
    r"|发(?:了|啦)(?:一?[条个段句])?(?:的)?语音(?:给?你|给大家)?(?:了|啦)?"
    r"|发(?:一?[条个段句])?语音给(?:你|大家)(?:了|啦)?"
)
_SYNTH_FAILED = "语音合成失败，未能发送语音，已改用文字回复："


def pending_reply(result, items):
    """Replace premature voice-sent claims before delivery confirmation."""
    if not any(item.kind == "voice" for item in items):
        return result, items

    def pending(text):
        return _CLAIM.sub(_PENDING, text)

    items = tuple(
        replace(i, text=pending(i.text)) if i.kind == "text" else i for i in items
    )
    messages = tuple(
        dict(m, content=pending(m["content"]))
        if m.get("role") == "assistant" and isinstance(m.get("content"), str) else m
        for m in result.turn_messages
    )
    return replace(
        result,
        final_text=pending(result.final_text),
        outbound_items=items,
        turn_messages=messages,
    ), items


def unavailable_reply(result):
    """Explicit voice requests must receive a visible unavailable explanation."""
    def honest(text):
        cleaned = _CLAIM.sub(_UNAVAILABLE, text or "").strip()
        if not cleaned:
            return _UNAVAILABLE
        if not _INABILITY.search(cleaned):
            return f"{_UNAVAILABLE}，以下用文字回复：{cleaned}"
        return cleaned

    items = tuple(
        replace(i, text=honest(i.text)) if i.kind == "text" else i
        for i in result.outbound_items
    )
    if not any(i.kind == "text" and i.text.strip() for i in items):
        items = (*items, OutboundItem(text=_UNAVAILABLE))
    final_text = "\n".join(i.text for i in items if i.kind == "text")
    messages = tuple(
        dict(m, content=honest(m["content"]))
        if m.get("role") == "assistant" and isinstance(m.get("content"), str) else m
        for m in result.turn_messages
    )
    return replace(result, final_text=final_text, outbound_items=items, turn_messages=messages)


def synthesis_failure_text(speech_text):
    return _SYNTH_FAILED + speech_text


def synthesis_failed_reply(result, speech_text, outbound_items):
    """Keep text content while visibly reporting synthesis failure."""
    fallback = synthesis_failure_text(speech_text)
    if result.final_text == speech_text:
        final_text = fallback
    elif speech_text in result.final_text:
        final_text = result.final_text.replace(speech_text, fallback)
    else:
        final_text = fallback if not result.final_text else result.final_text + "\n" + fallback
    messages = []
    items = []
    for item in outbound_items:
        if item.kind == "text":
            item = replace(item, text=_CLAIM.sub(_MESSAGES["failed"], item.text))
        items.append(item)
    for message in result.turn_messages:
        if message.get("role") == "tool":
            try:
                payload = json.loads(message.get("content", ""))
            except (TypeError, ValueError):
                payload = None
            if _is_voice_tool(payload, "failed"):
                payload["ok"] = False
                payload["summary"] = _MESSAGES["failed"]
                payload["error"] = "voice_synthesis_failed"
                message = dict(message, content=json.dumps(payload, ensure_ascii=False))
        elif message.get("role") == "assistant" and isinstance(message.get("content"), str):
            content = message["content"]
            if content == speech_text:
                content = fallback
            elif speech_text in content:
                content = content.replace(speech_text, fallback)
            message = dict(message, content=_CLAIM.sub(_MESSAGES["failed"], content))
        messages.append(message)
    final_text = _CLAIM.sub(_MESSAGES["failed"], final_text)
    return replace(
        result,
        final_text=final_text,
        outbound_items=tuple(items),
        turn_messages=tuple(messages),
    )


def notice_text(row, status):
    text = _MESSAGES[status]
    body = str(row["text"] or "").strip()
    if body:
        text += ("，文字内容：" if status == "failed" else "；请先核对是否收到。文字内容：") + body
    return text


def _is_voice_tool(payload, status):
    if not isinstance(payload, dict):
        return False
    summary = payload.get("summary")
    if status == "failed":
        return isinstance(summary, str) and "语音" in summary and (
            "选择语音" in summary or "语音发送" in summary or "等待确认" in summary
        )
    return isinstance(summary, str) and any(
        marker in summary for marker in ("选择语音", "语音发送", "语音正在发送", "等待确认")
    )


def _update_turns(conn, scope_id, event_id, status):
    candidate = event_id[4:] if event_id.startswith("bot:") else event_id
    candidates = [candidate[:-2], candidate] if candidate.endswith(":2") else [candidate]
    turn = None
    for event in candidates:
        turn = conn.execute(
            "SELECT id,messages_json FROM turns WHERE scope_id=? AND turn_id=?",
            (scope_id, "turn-" + event),
        ).fetchone()
        if turn:
            break
    if not turn:
        return
    try:
        messages = json.loads(turn["messages_json"])
    except (TypeError, ValueError):
        return
    if not isinstance(messages, list):
        return
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("role") == "tool":
            try:
                payload = json.loads(message.get("content", ""))
            except (TypeError, ValueError):
                continue
            if _is_voice_tool(payload, "sent"):
                payload["delivery_status"] = status
                payload["ok"] = status == "sent"
                payload["summary"] = _MESSAGES[status]
                if status == "sent":
                    payload.pop("error", None)
                else:
                    payload["error"] = "voice_delivery_" + status
                message["content"] = json.dumps(payload, ensure_ascii=False)
        elif message.get("role") == "assistant" and isinstance(message.get("content"), str):
            if _PENDING in message["content"]:
                message["content"] = message["content"].replace(_PENDING, _MESSAGES[status])
    conn.execute(
        "UPDATE turns SET messages_json=? WHERE id=?",
        (json.dumps(messages, ensure_ascii=False), turn["id"]),
    )


def _history(conn, row, status):
    norm = conn.execute(
        "SELECT id,scope_id,event_id,content,msg_type FROM normalized_messages "
        "WHERE is_bot=1 AND outbound_command_id=?",
        (row["command_id"],),
    ).fetchone()
    if not norm:
        return None
    scope_id, event_id = norm["scope_id"], norm["event_id"]
    clause = _MESSAGES[status]
    if status == "sent":
        content = str(norm["content"] or "")
        if row["status"] in ("failed", "uncertain"):
            for bad in (_MESSAGES["failed"], _MESSAGES["uncertain"]):
                content = content.replace(bad, "").strip()
            if not content:
                content = str(row["text"] or "")
            conn.execute(
                "UPDATE normalized_messages SET content=?,msg_type='voice' WHERE id=?",
                (content, norm["id"]),
            )
        else:
            resolved = content.replace(_PENDING, clause)
            if resolved != content:
                conn.execute(
                    "UPDATE normalized_messages SET content=? WHERE id=?",
                    (resolved, norm["id"]),
                )
        if norm["msg_type"] == "voice" or status == "sent":
            conn.execute(
                "UPDATE group_messages SET content=? WHERE scope_id=? AND event_id=? AND is_bot=1",
                (content, scope_id, event_id),
            )
    else:
        content = str(norm["content"] or "").strip()
        if not content:
            content = str(row["text"] or "").strip()
        if clause not in content:
            content = (content + "\n" + clause).strip()
        conn.execute(
            "UPDATE normalized_messages SET content=?,msg_type='text',media_id='',media_path='',"
            "media_mime='',media_summary='' WHERE id=?",
            (content, norm["id"]),
        )
        conn.execute(
            "UPDATE group_messages SET content=? WHERE scope_id=? AND event_id=? AND is_bot=1",
            (content, scope_id, event_id),
        )
    _update_turns(conn, scope_id, event_id, status)
    return dict(norm)


def reconcile(conn, row, status, now):
    """Report voice failure/uncertainty once, inside the outbox transaction."""
    if row["kind"] != "voice" or status not in _MESSAGES:
        return False
    meta = _history(conn, row, status)
    notice = "voice-note-" + row["command_id"]
    if status == "sent":
        if row["status"] in ("failed", "uncertain"):
            conn.execute(
                "UPDATE outbound_commands SET status='cancelled',last_error='late_ack',updated_at=? "
                "WHERE command_id=? AND status='pending' AND attempts=0",
                (now, notice),
            )
        return False
    scope = None
    if meta:
        scope = conn.execute(
            "SELECT scope_type,enabled FROM scopes WHERE scope_id=?", (meta["scope_id"],)
        ).fetchone()
    if scope and scope["scope_type"] == "group" and not scope["enabled"]:
        return False
    if conn.execute(
        "SELECT 1 FROM outbound_commands WHERE command_id=?", (notice,)
    ).fetchone():
        return False
    conn.execute(
        "INSERT INTO outbound_commands(command_id,conversation_id,text,created_at,updated_at) "
        "VALUES(?,?,?,?,?)",
        (notice, row["conversation_id"], notice_text(row, status), now, now),
    )
    conn.execute(
        "INSERT INTO outbound_senders(command_id,account_id,nickname,persona) "
        "SELECT ?,account_id,nickname,persona FROM outbound_senders WHERE command_id=?",
        (notice, row["command_id"]),
    )
    return True
