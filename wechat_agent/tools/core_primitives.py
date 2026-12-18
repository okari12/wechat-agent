"""Core minimal primitives bound strictly to `ToolContext.scope` and `ToolContext.actor`.

Primitives:
- `search_history`: strictly scope-locked read-only Silver message search + speaker stats
- `inspect_media`: strictly scope-locked on-demand Vision inspection of a stored `media_id`
  (with automatic objective `media_summary` writeback to Silver)
- `read_skill`: on-demand loader for zero-code Markdown SOPs in `skills/*.md`
"""

from __future__ import annotations

import base64
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from wechat_agent.core.preprocess import resolve_safe_media_path
from wechat_agent.core.skills import SkillCatalog
from wechat_agent.core.tools import ToolContext, ToolRegistry, ToolSpec
from wechat_agent.storage.group_history import Transcript, TZ_CN, period_since
from wechat_agent.types import ToolResult

MAX_HISTORY_CHARS: int = 20000


def _h_search_history(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    query = str(args.get("query") or ctx.raw_args or "").strip()
    sender_name = str(args.get("sender_name") or "").strip()
    raw_hours = args.get("hours")
    if raw_hours is None or str(raw_hours).strip() == "":
        hours = 24.0
    else:
        try:
            hours = float(raw_hours)
        except (TypeError, ValueError):
            hours = 24.0
    # hours <= 0 means ALL stored history since the bot joined this conversation
    all_time = hours <= 0
    if not all_time:
        hours = min(8760.0, max(1.0, hours))

    try:
        limit = min(200, max(1, int(args.get("limit") or 50)))
    except (TypeError, ValueError):
        limit = 50

    period = str(args.get("period") or "").strip().lower()
    if period in ("today", "今日", "week", "本周"):
        cutoff, range_label = period_since(period)
    else:
        cutoff = 0.0 if all_time else (time.time() - hours * 3600.0)
        range_label = "全部历史" if all_time else f"近 {hours:g}h"
    resolved_uid = ""
    if sender_name:
        match, options = ctx.memory.resolve_member(sender_name)
        if match is None and len(options) > 1:
            msg = "有多位群友符合这个名字，请确认具体成员。"
            return ToolResult(ok=False, error="ambiguous", display_text=msg, llm_summary=msg)
        if match is not None:
            resolved_uid = match[0]

    history = Transcript(ctx.db, ctx.scope.scope_id, ctx.event_id)
    with ctx.db.read() as conn:
        selected, total_matched, earliest, stat_rows = history.window(conn, since=cutoff).search(
            conn, query=query, sender_id=resolved_uid, sender_name=sender_name, limit=limit,
        )
    if not selected:
        msg = f"{range_label}内未找到匹配的历史消息。"
        return ToolResult(ok=True, data={"count": 0, "total_matched": 0}, display_text=msg, llm_summary=msg)

    earliest_ts = datetime.fromtimestamp(float(earliest), TZ_CN).strftime("%Y-%m-%d %H:%M")

    lines: list[str] = []
    for r in selected:
        ts = datetime.fromtimestamp(float(r["source_time"]), TZ_CN).strftime("%m-%d %H:%M")
        speaker = str(r["sender_name"] or "群友")
        if int(r.get("is_bot") or 0) == 1:
            speaker = f"{speaker}(机器人)"
        parts: list[str] = []
        mid = str(r["media_id"] or "")
        msum = str(r["media_summary"] or "").strip()
        if mid:
            parts.append(f"[图片 #{mid}" + (f": {msum}]" if msum else "]"))
        content = str(r["content"] or "").strip()
        if content and not (mid and content in ("[图片]", "[用户发送了一张图片]")):
            parts.append(content[:220])
        rsum = str(r["refer_summary"] or "").strip()
        if rsum:
            parts.append(f"(引用 {rsum[:120]})")
        lines.append(f"[{ts} {speaker}] " + " ".join(parts))

    # Reserve space for the header and the speaker ranking.
    budgeted: list[str] = []
    used_chars = 0
    for ln in reversed(lines):
        if used_chars + len(ln) + 1 > MAX_HISTORY_CHARS - 1500 and budgeted:
            break
        budgeted.append(ln)
        used_chars += len(ln) + 1
    budgeted.reverse()

    header = (
        f"🔎 共命中 {total_matched} 条本会话记录（{range_label}，东八区时间，库中最早命中：{earliest_ts}，"
        f"当前返回最新 {len(budgeted)} 条；所有发言人均按真实微信账号落库，若群友复制复读机器人的话仍属该群友本人发出；"
        f"以上仅本群闲聊片段，不含成员真实工作与产出，不可据此贬低个人能力）："
    )
    if stat_rows and not query and not sender_name:
        top_str = "、".join(f"{name[:64]}({cnt})" for name, cnt in stat_rows)
        header += f"\n发言统计：{top_str}"
    text = header + "\n" + "\n".join(budgeted)
    return ToolResult(
        ok=True,
        data={
            "count": len(budgeted),
            "total_matched": total_matched,
            "earliest_time": earliest_ts,
        },
        display_text=text,
        llm_summary=text,
    )


def _h_inspect_media(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    if ctx.provider is None:
        return ToolResult(ok=False, display_text="模型后端未就绪。", error="no_provider")
    media_id = str(args.get("media_id") or ctx.raw_args).strip().lstrip("#")
    question = str(args.get("question") or "").strip()
    if not media_id:
        msg = "请提供要查看的媒体编号（例如 media_id='img_xxxx'）。"
        return ToolResult(ok=False, display_text=msg, llm_summary=msg, error="missing_media_id")

    with ctx.db.read() as conn:
        row = conn.execute(
            """
            SELECT id, sender_name, media_path, media_mime, media_summary, content
            FROM normalized_messages
            WHERE scope_id = ? AND media_id = ?
            ORDER BY id DESC LIMIT 1
            """,
            (ctx.scope.scope_id, media_id),
        ).fetchone()
    if row is None:
        msg = f"当前会话中未找到编号为 #{media_id} 的图片记录。"
        return ToolResult(ok=False, display_text=msg, llm_summary=msg, error="media_not_found")

    existing_summary = str(row["media_summary"] or "").strip()
    raw_path = str(row["media_path"] or "").strip()
    if ctx.config is not None:
        media_path = resolve_safe_media_path(ctx.config.media_dir, raw_path)
    else:
        cand = Path(raw_path).resolve() if raw_path else None
        media_path = cand if (cand is not None and cand.is_file()) else None

    if media_path is None:
        if existing_summary:
            msg = f"原图文件已过期清理，但历史视觉摘要为：{existing_summary}"
            return ToolResult(ok=True, data={"cached_only": True}, display_text=msg, llm_summary=msg)
        msg = f"图片 #{media_id} 的本地文件已不存在，无法重新看图。"
        return ToolResult(ok=False, display_text=msg, llm_summary=msg, error="media_file_missing")

    mime = str(row["media_mime"] or "image/jpeg")
    b64 = base64.b64encode(media_path.read_bytes()).decode("ascii")
    prompt = (
        f"请仔细查看这张由 {row['sender_name']} 发送的图片并回答：{question}\n"
        "请只描述真实看到的画面内容、文字或人物，不要编造。"
        if question
        else f"请用简洁客观的中文描述这张由 {row['sender_name']} 发送的图片核心内容（画面主体、文字、梗或人物），不超过 120 字。"
    )
    resp = ctx.provider.chat(
        instructions="你是精准的视觉识图助手，只根据图片真实画面作答，不臆测。",
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                ],
            }
        ],
        tools=(),
        timeout_s=40.0,
    )
    answer = resp.content.strip() or "未能识别出图片内容。"

    # Only backfill objective media_summary when no narrow question skewed the answer (atomic empty guard)
    if not existing_summary and not question and answer:
        short_sum = answer.replace("\n", " ")[:100]
        with ctx.db.transaction() as conn:
            conn.execute(
                "UPDATE normalized_messages SET media_summary = ? WHERE id = ? AND scope_id = ? AND media_summary = ''",
                (short_sum, int(row["id"]), ctx.scope.scope_id),
            )

    return ToolResult(ok=True, data={"media_id": media_id}, display_text=answer, llm_summary=answer)


def _h_read_skill(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    skill_name = str(args.get("skill_name") or ctx.raw_args).strip()
    skills_dir = ctx.config.skills_dir if ctx.config is not None else Path("./skills")
    catalog = ctx.skills or SkillCatalog.read(skills_dir, ctx.config.optional_skills if ctx.config else ())
    specs = {spec.name: spec for spec in catalog.skills}
    if not specs:
        msg = "当前尚未配置任何 Skills。"
        return ToolResult(ok=False, display_text=msg, llm_summary=msg, error="no_skills")

    spec = specs.get(skill_name)
    if spec is None:
        # Case-insensitive or prefix fallback
        low = skill_name.lower()
        for k, v in specs.items():
            if k.lower() == low or low in k.lower():
                spec = v
                break
    if spec is None:
        avail = ", ".join(sorted(specs.keys()))
        msg = f"未找到技能「{skill_name}」。当前可用技能：{avail}"
        return ToolResult(ok=False, display_text=msg, llm_summary=msg, error="skill_not_found")

    return ToolResult(
        ok=True,
        data={"skill": spec.name, "mounted_tools": list(spec.tools)},
        display_text=spec.body,
        llm_summary=f"【Skill: {spec.name}】\n{spec.body}",
    )


def register_core_primitives(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="search_history",
            commands=("/查记录", "/history"),
            expose_to_llm=True,
            help_group="实用",
            help_usage="/查记录 <关键词>",
            help_desc="在本会话 Silver 历史里按关键词、发言人或时间检索",
            description="在当前会话（严格隔离，绝不跨群）的标准聊天记录中按关键词、发言人或时间范围检索历史消息与活跃统计。",
            parameters_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "要搜索的关键词（留空则按时间返回最近消息）"},
                    "sender_name": {"type": "string", "description": "按发言人昵称过滤（可选）"},
                    "period": {"type": "string", "enum": ["today", "week"],
                               "description": "today 从北京时间零点起，week 为近七天。有此项时优先于 hours。"},
                    "hours": {"type": "number", "description": "回溯小时数，默认 24。传 0 表示全部历史。"},
                    "limit": {"type": "integer", "description": "返回条数上限，默认 50，最大 200"},
                },
                "additionalProperties": False,
            },
            handler=_h_search_history,
        )
    )
    registry.register(
        ToolSpec(
            name="inspect_media",
            commands=(),
            expose_to_llm=True,
            expensive=True,
            description="按编号查看当前会话中曾发过的某张历史图片（如上下文里出现的 `[图片 #img_xxxx]`），调用视觉模型看图并回答问题。",
            parameters_schema={
                "type": "object",
                "properties": {
                    "media_id": {"type": "string", "description": "图片编号，如 img_xxxx"},
                    "question": {"type": "string", "description": "想针对这张图确认的具体问题（可选）"},
                },
                "required": ["media_id"],
                "additionalProperties": False,
            },
            handler=_h_inspect_media,
        )
    )
    registry.register(
        ToolSpec(
            name="read_skill",
            commands=(),
            expose_to_llm=True,
            description="按需读取 skills/ 目录下的玩法/流程说明书（参考系统指令里的可用技能库列表）。",
            parameters_schema={
                "type": "object",
                "properties": {
                    "skill_name": {"type": "string", "description": "技能名称，如 group_insights / group_games / social_share"},
                },
                "required": ["skill_name"],
                "additionalProperties": False,
            },
            handler=_h_read_skill,
        )
    )
