"""Optional native WeChat quote-reply and true @mention targeting for V2.

Ordinary replies skip this tool completely (keeping fast direct delivery + bubble splitting).
When the model explicitly wants to natively quote a specific message or trigger a real WeChat
@mention notification in a group, it calls `reply_target`.
"""

from __future__ import annotations

import json
from typing import Any

from wechat_agent.core.tools import ToolContext, ToolRegistry, ToolSpec
from wechat_agent.types import ToolResult

_MAX_MENTIONS = 3
_RESERVED_NAMES = {"所有人", "全体成员", "all", "everyone"}


def _resolve_quote(
    ctx: ToolContext, *, quote_text: str, quote_sender: str
) -> dict[str, str] | None:
    if not quote_text and not quote_sender:
        return None
    want_current = quote_text.strip().lower() in ("current", "this", "当前", "这条")
    with ctx.db.read() as conn:
        if want_current and ctx.event_id:
            row = conn.execute(
                "SELECT server_msg_id, sender_name, content FROM normalized_messages "
                "WHERE scope_id=? AND event_id=? LIMIT 1",
                (ctx.scope.scope_id, ctx.event_id),
            ).fetchone()
            if row and str(row["content"] or "").strip():
                return {
                    "serverMsgId": str(row["server_msg_id"] or ""),
                    "sender": str(row["sender_name"] or ""),
                    "text": str(row["content"] or "").strip()[:500],
                }
        rows = conn.execute(
            "SELECT server_msg_id, sender_name, content FROM normalized_messages "
            "WHERE scope_id=? AND is_bot=0 AND content != '' ORDER BY id DESC LIMIT 60",
            (ctx.scope.scope_id,),
        ).fetchall()

    q_norm = " ".join(quote_text.split()).casefold()
    s_norm = quote_sender.strip().casefold()
    for row in rows:
        sender = str(row["sender_name"] or "").strip()
        content = str(row["content"] or "").strip()
        if not content:
            continue
        if s_norm and s_norm not in sender.casefold():
            continue
        if q_norm and not want_current and q_norm not in " ".join(content.split()).casefold():
            continue
        return {
            "serverMsgId": str(row["server_msg_id"] or ""),
            "sender": sender,
            "text": content[:500],
        }
    return None


def _resolve_mentions(ctx: ToolContext, raw_mentions: list[Any]) -> list[dict[str, str]]:
    if ctx.scope.scope_type != "group" or not raw_mentions:
        return []
    candidates: list[tuple[str, str, set[str]]] = []
    seen_uid: set[str] = set()
    with ctx.db.read() as conn:
        for row in conn.execute(
            "SELECT user_id, display_name, aliases_json FROM known_members WHERE scope_id=? ORDER BY last_seen_at DESC LIMIT 100",
            (ctx.scope.scope_id,),
        ).fetchall():
            uid = str(row["user_id"] or "").strip()
            name = str(row["display_name"] or "").strip()
            if not uid or not name or uid in seen_uid:
                continue
            seen_uid.add(uid)
            aliases = {name.casefold()}
            try:
                for a in json.loads(row["aliases_json"] or "[]"):
                    if isinstance(a, str) and a.strip():
                        aliases.add(a.strip().casefold())
            except (TypeError, ValueError):
                pass
            candidates.append((uid, name, aliases))
        for row in conn.execute(
            "SELECT DISTINCT sender_id, sender_name FROM normalized_messages "
            "WHERE scope_id=? AND is_bot=0 ORDER BY id DESC LIMIT 60",
            (ctx.scope.scope_id,),
        ).fetchall():
            uid = str(row["sender_id"] or "").strip()
            name = str(row["sender_name"] or "").strip()
            if not uid or not name or uid in seen_uid:
                continue
            seen_uid.add(uid)
            candidates.append((uid, name, {name.casefold()}))

    resolved: list[dict[str, str]] = []
    added_names: set[str] = set()
    for raw in raw_mentions:
        want = str(raw or "").strip().lstrip("@＠").strip()
        if not want or want.casefold() in _RESERVED_NAMES:
            continue
        key = want.casefold()
        hit = next(((uid, name) for uid, name, aliases in candidates if key in aliases), None)
        if hit is None:
            hit = next(((uid, name) for uid, name, _ in candidates if key in name.casefold()), None)
        uid, display = hit if hit is not None else ("", want)
        if display.casefold() in added_names:
            continue
        added_names.add(display.casefold())
        resolved.append({"name": display, "userId": uid})
        if len(resolved) >= _MAX_MENTIONS:
            break
    return resolved


def _h_reply_target(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    quote_text = str(args.get("quote_text") or "").strip()
    quote_sender = str(args.get("quote_sender") or "").strip()
    raw_mentions = args.get("mentions")
    if isinstance(raw_mentions, str):
        raw_mentions = [raw_mentions]
    mentions_in = raw_mentions if isinstance(raw_mentions, list) else []

    addressing: dict[str, Any] = {}
    notes: list[str] = []
    if quote_text or quote_sender:
        quote = _resolve_quote(ctx, quote_text=quote_text, quote_sender=quote_sender)
        if quote:
            addressing["quote"] = quote
            notes.append(f"引用 {quote['sender']}：「{quote['text'][:30]}」")
        else:
            notes.append("未找到匹配的引用消息（将直接回复）")
    if mentions_in:
        mentions = _resolve_mentions(ctx, mentions_in)
        if mentions:
            addressing["mentions"] = mentions
            notes.append("原生 @ " + "、".join(m["name"] for m in mentions))

    if not addressing:
        msg = "未匹配到有效的引用目标或 @ 对象，直接回复正文即可。"
        return ToolResult(ok=False, error="addressing_empty", display_text=msg, llm_summary=msg)

    summary = (
        f"已设定本轮回复方式（{'；'.join(notes)}）。"
        "现在直接输出回复正文即可；已设置原生 @ 的群友不需要在正文开头重复写 @昵称。"
    )
    return ToolResult(
        ok=True,
        data={"_reply_addressing": addressing, "summary": "；".join(notes)},
        display_text=summary,
        llm_summary=summary,
    )


def register_addressing_tools(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="reply_target",
            expose_to_llm=True,
            description=(
                "可选：让本轮微信回复使用原生「引用消息」或原生真「@ 群友提醒」。"
                "普通闲聊无需调用；仅在需要点名 @ 提醒某位群友，或专门引用某条历史/当前消息回复时调用。"
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "quote_text": {
                        "type": "string",
                        "description": "可选：要引用的消息原文片段，或填 'current' 表示引用当前触发消息",
                    },
                    "quote_sender": {
                        "type": "string",
                        "description": "可选：被引用消息的发送者昵称，配合 quote_text 精确定位",
                    },
                    "mentions": {
                        "type": "array",
                        "items": {"type": "string"},
                        "maxItems": 3,
                        "description": "可选：要触发微信真 @ 提醒的群友昵称列表（最多 3 人，不含 @ 符号）",
                    },
                },
                "additionalProperties": False,
            },
            handler=_h_reply_target,
        )
    )
