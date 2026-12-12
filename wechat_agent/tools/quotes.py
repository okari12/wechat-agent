"""Group quotes plugin (/录金句, /金句, /金句榜, /删金句) strictly isolated per group Scope."""

from __future__ import annotations

import random
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from wechat_agent.core.tools import ToolContext, ToolRegistry, ToolSpec
from wechat_agent.types import ToolResult

TZ_CN = timezone(timedelta(hours=8))


def _h_save_quote(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    raw = str(args.get("content") or ctx.raw_args).strip()
    author_hint = str(args.get("author") or "").strip()
    now = time.time()

    if raw:
        author_id = ctx.actor.user_id
        author_name = ctx.actor.display_name
        content = raw
        if author_hint:
            match, _ = ctx.memory.resolve_member(author_hint)
            if match is not None:
                author_id, author_name = match
            else:
                author_name = author_hint
        else:
            for sep in ("：", ":"):
                if sep in raw:
                    left, right = raw.split(sep, 1)
                    if 1 <= len(left.strip()) <= 16 and right.strip():
                        match, _ = ctx.memory.resolve_member(left.strip())
                        if match is not None:
                            author_id, author_name = match
                            content = right.strip()
                        break
    else:
        # Zero-arg: capture the latest non-bot, non-command message in this group
        with ctx.db.read() as conn:
            row = conn.execute(
                """
                SELECT sender_id, sender_name, content
                FROM group_messages
                WHERE scope_id = ? AND is_bot = 0 AND event_id != ?
                  AND content NOT LIKE '/%'
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                (ctx.scope.scope_id, ctx.event_id),
            ).fetchone()
        if row is None or not str(row["content"]).strip():
            return ToolResult(
                ok=False,
                display_text="最近没有可收录的群友发言哦，也可以直接发 `/录金句 内容`。",
                error="no_recent_message",
            )
        author_id = str(row["sender_id"])
        author_name = str(row["sender_name"])
        content = str(row["content"]).strip()

    with ctx.db.transaction() as conn:
        cur = conn.execute(
            """
            INSERT INTO group_quotes
                (scope_id, author_id, author_name, content, saved_by_id, saved_by_name, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ctx.scope.scope_id,
                author_id,
                author_name,
                content[:300],
                ctx.actor.user_id,
                ctx.actor.display_name,
                now,
            ),
        )
        qid = int(cur.lastrowid)

    msg = f"✨ 已收录群金句 #{qid}\n「{content[:300]}」\n—— {author_name}"
    return ToolResult(
        ok=True,
        data={"id": qid, "author": author_name, "content": content[:300]},
        display_text=msg,
        llm_summary=msg,
    )


def _h_random_quote(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    query = str(args.get("keyword") or ctx.raw_args).strip()
    with ctx.db.read() as conn:
        if query:
            rows = conn.execute(
                """
                SELECT id, author_name, content, created_at
                FROM group_quotes
                WHERE scope_id = ? AND (author_name LIKE ? OR content LIKE ?)
                ORDER BY id DESC
                LIMIT 50
                """,
                (ctx.scope.scope_id, f"%{query}%", f"%{query}%"),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, author_name, content, created_at
                FROM group_quotes
                WHERE scope_id = ?
                ORDER BY id DESC
                LIMIT 100
                """,
                (ctx.scope.scope_id,),
            ).fetchall()

    if not rows:
        msg = "本群还没有收录金句哦，发 `/录金句` 即可收录上一条群友发言！"
        return ToolResult(ok=True, data={"quote": None}, display_text=msg, llm_summary=msg)

    picked = random.choice(rows)
    day = datetime.fromtimestamp(float(picked["created_at"]), TZ_CN).strftime("%Y-%m-%d")
    text = f"💬 群金句 #{picked['id']}（{day}）\n「{picked['content']}」\n—— {picked['author_name']}"
    return ToolResult(
        ok=True,
        data={
            "id": int(picked["id"]),
            "author": str(picked["author_name"]),
            "content": str(picked["content"]),
            "date": day,
        },
        display_text=text,
        llm_summary=f"#{picked['id']} {picked['author_name']}：「{picked['content']}」（{day}）",
    )


def _h_quote_board(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    with ctx.db.read() as conn:
        rows = conn.execute(
            """
            SELECT author_name, COUNT(*) AS cnt
            FROM group_quotes
            WHERE scope_id = ?
            GROUP BY author_id
            ORDER BY cnt DESC
            LIMIT 10
            """,
            (ctx.scope.scope_id,),
        ).fetchall()
        total = conn.execute(
            "SELECT COUNT(*) FROM group_quotes WHERE scope_id = ?",
            (ctx.scope.scope_id,),
        ).fetchone()[0]

    if not rows:
        return ToolResult(ok=True, display_text="本群金句榜还是空的，快用 `/录金句` 记几条名言吧！")

    medals = ("🥇", "🥈", "🥉")
    lines = [f"🏆 本群金句榜（共收录 {total} 条）"]
    for idx, r in enumerate(rows):
        prefix = medals[idx] if idx < 3 else f"{idx + 1}."
        lines.append(f"{prefix} {r['author_name']}：{r['cnt']} 条")
    return ToolResult(ok=True, display_text="\n".join(lines))


def _h_delete_quote(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    raw = ctx.raw_args.strip().lstrip("#")
    if not raw.isdigit():
        return ToolResult(ok=False, display_text="用法：/删金句 <编号>", error="invalid_id")
    with ctx.db.transaction() as conn:
        cur = conn.execute(
            "DELETE FROM group_quotes WHERE id = ? AND scope_id = ?",
            (int(raw), ctx.scope.scope_id),
        )
    if cur.rowcount <= 0:
        return ToolResult(ok=False, display_text=f"本群未找到编号 #{raw} 的金句。", error="not_found")
    return ToolResult(ok=True, display_text=f"已删除本群金句 #{raw}。")


def register_quote_tools(registry: ToolRegistry) -> None:
    specs = (
        ToolSpec(
            name="save_quote",
            commands=("/录金句", "/savequote"),
            scopes=("group",),
            expose_to_llm=True,
            skill_scoped=True,
            help_group="群聊",
            help_usage="/录金句 [内容]",
            help_desc="收录上一条群友发言（或指定内容）进金句库",
            description="把本群刚说的一句经典发言（不传 content 时自动抓上一条群友发言）或指定内容收录进本群金句库。",
            parameters_schema={
                "type": "object",
                "properties": {
                    "content": {"type": "string", "description": "可选：要收录的金句原文；留空则自动收录上一条群友发言"},
                    "author": {"type": "string", "description": "可选：发言人昵称"},
                },
                "additionalProperties": False,
            },
            handler=_h_save_quote,
        ),
        ToolSpec(
            name="random_quote",
            commands=("/金句", "/quote"),
            scopes=("group",),
            expose_to_llm=True,
            skill_scoped=True,
            help_group="群聊",
            help_usage="/金句 [关键词]",
            help_desc="随机回顾一条本群金句",
            description="从当前群聊金句库随机抽取一条金句（只读，严格限定在当前群）",
            parameters_schema={
                "type": "object",
                "properties": {
                    "keyword": {"type": "string", "description": "可选：按作者或内容关键词筛选"}
                },
                "additionalProperties": False,
            },
            handler=_h_random_quote,
        ),
        ToolSpec(
            name="quote_board",
            commands=("/金句榜",),
            scopes=("group",),
            expose_to_llm=False,
            help_group="群聊",
            help_usage="/金句榜",
            help_desc="查看本群金句贡献排行",
            description="查看当前群聊谁贡献的金句最多（只读）。",
            parameters_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=_h_quote_board,
        ),
        ToolSpec(
            name="delete_quote",
            commands=("/删金句",),
            scopes=("group",),
            required_capability="manage_quotes",
            help_group="管理",
            help_usage="/删金句 <编号>",
            help_desc="删除本群指定编号的金句",
            handler=_h_delete_quote,
        ),
    )
    for s in specs:
        registry.register(s)
