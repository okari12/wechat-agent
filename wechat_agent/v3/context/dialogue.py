"""Natural WeChat group-dialogue rendering for LLM wire messages.

Converts V3's canonical structured first user payload (already redacted by egress) into
V2-style multi-turn user/assistant dialogue plus a clean ambient chat block, avoiding
metadata-heavy JSON blobs in casual conversation while preserving all tool handles and
structured fields when present.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

_CHAT_CONSUMED = frozenset({
    "nearby",
    "turns",
    "preferences",
    "group_notes",
    "profile",
    "style",
    "request",
    "now",
    "quote",
    "quote_unavailable",
    "earlier",
    "trigger",
})
_JOIN_CONSUMED = frozenset({"text", "mode", "stickers", "role", "nearby"})


def _short_time(at: str, now: str = "") -> str:
    at = str(at or "").strip()
    if not at:
        return ""
    if " " in at:
        date_part, _, time_part = at.partition(" ")
        if now and now.startswith(date_part + " "):
            return time_part
        return time_part if len(time_part) == 5 else at
    return at


def _format_nearby(nearby: Sequence[dict[str, Any]], *, now: str = "", trigger: dict[str, Any] | None = None) -> str:
    if not nearby:
        return ""
    ref_speakers: dict[str, str] = {}
    for row in nearby:
        if ref := row.get("ref"):
            ref_speakers[str(ref)] = "你" if row.get("origin") == "assistant" else str(row.get("speaker") or "群友")

    lines = ["[本群最近聊天记录（背景参考）]"]
    uids: dict[str, str] = {}
    for row in nearby:
        if not isinstance(row, dict):
            continue
        is_bot = row.get("origin") == "assistant"
        speaker = "你" if is_bot else str(row.get("speaker") or "群友")
        stamp = _short_time(str(row.get("at") or ""), now)
        prefix = f"{stamp} [{speaker}]" if stamp else f"[{speaker}]"
        if reply_ref := row.get("reply_to"):
            target = ref_speakers.get(str(reply_ref))
            prefix += f" (回复 {target})" if target else " (回复上文)"

        text = str(row.get("text") or "").strip()
        kind = str(row.get("kind") or "")
        if is_bot and kind == "forward_bundle":
            body = f"(转发卡片) {text}" if text else "[转发卡片]"
        elif is_bot and kind and not text:
            body = f"[{kind}]"
        else:
            body = text or (f"[{kind}]" if kind else "")
        if desc := row.get("image_description"):
            body = f"{body}（图：{desc}）" if body else f"[图片]（图：{desc}）"
        if not body:
            continue
        occ = row.get("occurrences")
        if isinstance(occ, int) and occ > 1:
            body += f" ×{occ}"
        if msg_id := row.get("msg"):
            body += f" [{msg_id}]"
        if (uid := row.get("uid")) and not is_bot:
            uids.setdefault(speaker, str(uid))
        lines.append(f"{prefix}: {body}")

    if isinstance(trigger, dict) and trigger.get("uid"):
        req_speaker = next((str(r.get("speaker") or "") for r in reversed(nearby) if r.get("requester")), "")
        if req_speaker:
            uids.setdefault(req_speaker, str(trigger["uid"]))

    if uids:
        lines.append("[群友 uid] " + ", ".join(f"{name}={uid}" for name, uid in uids.items()))
    return "\n".join(lines) if len(lines) > 1 else ""


def _render_chat(data: dict[str, Any], images: list[dict[str, Any]]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    for turn in data.get("turns") or ():
        if not isinstance(turn, dict):
            continue
        question = str(turn.get("question") or "").strip()
        answer = str(turn.get("answer") or "").strip()
        if question and answer:
            messages.append({"role": "user", "content": question})
            messages.append({"role": "assistant", "content": answer})

    sections: list[str] = []
    if profile := data.get("profile"):
        sections.append(f"[对方资料]\n{json.dumps(profile, ensure_ascii=False)}")
    notes = [str(item).strip() for item in (data.get("group_notes") or ()) if str(item).strip()]
    if notes:
        sections.append("[群备注]\n" + "\n".join(f"- {item}" for item in notes))
    prefs = [str(item).strip() for item in (data.get("preferences") or ()) if str(item).strip()]
    if prefs:
        sections.append("[对方偏好]\n" + "\n".join(f"- {item}" for item in prefs))
    style = data.get("style")
    if isinstance(style, dict):
        extra_style = {k: v for k, v in style.items() if k not in ("name", "style") and v not in ("", None, [], {})}
        if extra_style:
            sections.append("[偏好设置] " + ", ".join(f"{k}={v}" for k, v in extra_style.items()))

    now = str(data.get("now") or "").strip()
    trigger = data.get("trigger") if isinstance(data.get("trigger"), dict) else None
    nearby_block = _format_nearby(data.get("nearby") or (), now=now, trigger=trigger)
    if nearby_block:
        sections.append(nearby_block)

    current_lines: list[str] = []
    if now:
        header = f"（当前时间 {now}）"
        if trigger and trigger.get("msg"):
            header += f" [当前消息 {trigger['msg']}]"
        current_lines.append(header)
    elif trigger and trigger.get("msg"):
        current_lines.append(f"[当前消息 {trigger['msg']}]")

    quote = data.get("quote")
    if isinstance(quote, dict) and (quote.get("text") or quote.get("author")):
        author = str(quote.get("author") or quote.get("speaker") or "上文")
        qtext = str(quote.get("text") or "").strip()
        current_lines.append(f"[引用 {author} 的消息：{qtext}]" if qtext else f"[引用 {author} 的消息]")
    elif data.get("quote_unavailable"):
        current_lines.append("[提示：引用的原消息当前看不到]")

    for line in data.get("earlier") or ():
        text = str(line or "").strip()
        if text:
            current_lines.append(text)

    request_text = str(data.get("request") or "").strip()
    if request_text:
        current_lines.append(request_text)
    if current_lines:
        sections.append("\n".join(current_lines))

    extras = {
        k: v for k, v in data.items()
        if k not in _CHAT_CONSUMED and v not in ("", None, [], {})
    }
    if extras:
        sections.append("[附加信息]\n" + json.dumps(extras, ensure_ascii=False, separators=(",", ":")))

    final_text = "\n\n".join(sections) if sections else request_text
    content: Any = [{"type": "text", "text": final_text}, *images] if images else final_text
    messages.append({"role": "user", "content": content})
    return messages


def _render_participation(data: dict[str, Any]) -> list[dict[str, Any]]:
    sections: list[str] = []
    nearby_block = _format_nearby(data.get("nearby") or ())
    if nearby_block:
        sections.append(nearby_block)
    mode = str(data.get("mode") or "free")
    text = str(data.get("text") or "").strip()
    sections.append(f"[当前群里刚发的一句（模式：{mode}，没人@你）]\n{text}")
    stickers = [str(label).strip() for label in (data.get("stickers") or ()) if str(label).strip()]
    if stickers:
        sections.append("[可用表情] " + "、".join(stickers))
    extras = {
        k: v for k, v in data.items()
        if k not in _JOIN_CONSUMED and v not in ("", None, [], {})
    }
    if extras:
        sections.append("[附加信息] " + json.dumps(extras, ensure_ascii=False, separators=(",", ":")))
    return [{"role": "user", "content": "\n\n".join(sections)}]


def render_messages(messages: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Render V3's structured first user message as natural WeChat dialogue.

    Returns ``list(messages)`` unchanged for non-JSON or non-conversational payloads, and
    always keeps ``messages[1:]`` (tool calls, tool outputs, previews, albums) intact.
    """
    if not messages:
        return []
    first = messages[0]
    if not isinstance(first, dict) or first.get("role") != "user":
        return list(messages)
    content = first.get("content")
    images: list[dict[str, Any]] = []
    if isinstance(content, str):
        raw = content
    elif isinstance(content, list) and content and isinstance(content[0], dict) and content[0].get("type") == "text":
        raw = str(content[0].get("text") or "")
        images = list(content[1:])
    else:
        return list(messages)
    stripped = raw.strip()
    if not stripped.startswith("{") or not stripped.endswith("}"):
        return list(messages)
    try:
        data = json.loads(stripped)
    except (ValueError, RecursionError):
        return list(messages)
    if not isinstance(data, dict):
        return list(messages)
    if "request" in data:
        prefix = _render_chat(data, images)
    elif "mode" in data and "text" in data:
        prefix = _render_participation(data)
    else:
        return list(messages)
    return [*prefix, *messages[1:]]
