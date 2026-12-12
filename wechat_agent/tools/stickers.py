"""Persona-scoped sticker library (/stickers, /存表情, /发表情, /删表情) + native LLM `send_sticker` tool."""

from __future__ import annotations

import json
import random
import re
import shutil
import time
from pathlib import Path
from typing import Any

from wechat_agent.core.tools import ToolContext, ToolRegistry, ToolSpec
from wechat_agent.storage.db import Database
from wechat_agent.types import OutboundItem, ToolResult

_IMG_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
_SAFE_TAG_RE = re.compile(r"[^\w\u4e00-\u9fff-]+")


def sanitize_tag(tag: str) -> str:
    return _SAFE_TAG_RE.sub("", tag.strip())[:24]


def _current_persona(ctx: ToolContext) -> str:
    default = ctx.config.default_persona if ctx.config else "assistant"
    with ctx.db.read() as conn:
        row = conn.execute("SELECT persona FROM scopes WHERE scope_id = ?", (ctx.scope.scope_id,)).fetchone()
    return str(row["persona"] or default) if row else default


def _stickers_root(ctx: ToolContext) -> Path:
    return ctx.config.stickers_dir if ctx.config else Path("./data/stickers")


def list_persona_stickers(stickers_root: Path, persona: str) -> dict[str, list[tuple[str, Path]]]:
    """Return `{tag: [(pack_name, file_path), ...]}` for `persona` + optional `common`."""
    tags: dict[str, list[tuple[str, Path]]] = {}
    for pack in (persona, "common"):
        pack_dir = stickers_root / pack
        if not pack_dir.is_dir():
            continue
        for p in sorted(pack_dir.iterdir()):
            if not p.is_file() or p.suffix.lower() not in _IMG_EXTS:
                continue
            # Filename convention: `<tag>.png` or `<tag>_2.png`
            tag = p.stem.split("_", 1)[0]
            if tag:
                tags.setdefault(tag, []).append((pack, p))
    return tags


def pick_sticker(stickers_root: Path, persona: str, tag: str) -> tuple[str, Path] | None:
    catalog = list_persona_stickers(stickers_root, persona)
    if not catalog:
        return None
    q = sanitize_tag(tag)
    if q in catalog:
        return random.choice(catalog[q])
    for k, items in catalog.items():
        if q and (q in k or k in q):
            return random.choice(items)
    return None


def pending_upload_key(scope_id: str, user_id: str) -> str:
    return f"pending_sticker:{scope_id}:{user_id}"


def consume_pending_sticker_upload(
    *,
    db: Database,
    stickers_root: Path,
    scope_id: str,
    user_id: str,
    persona: str,
    src_image_path: Path,
) -> tuple[str, Path] | None:
    """If admin previously armed `/存表情 <tag>`, save the uploaded image and clear the arm."""
    key = pending_upload_key(scope_id, user_id)
    with db.transaction() as conn:
        row = conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
        if row is None:
            return None
        meta = json.loads(row["value"])
        conn.execute("DELETE FROM kv_state WHERE key = ?", (key,))
        if time.time() - float(meta.get("created_at") or 0) > 180.0:
            return None
        tag = sanitize_tag(str(meta.get("tag") or ""))
        if not tag:
            return None

    pack_dir = stickers_root / persona
    pack_dir.mkdir(parents=True, exist_ok=True)
    ext = src_image_path.suffix.lower() if src_image_path.suffix.lower() in _IMG_EXTS else ".jpg"
    existing = list(pack_dir.glob(f"{tag}*"))
    fname = f"{tag}{ext}" if not existing else f"{tag}_{len(existing) + 1}{ext}"
    dst = pack_dir / fname
    shutil.copy2(src_image_path, dst)
    return tag, dst


def _h_list_stickers(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    persona = _current_persona(ctx)
    catalog = list_persona_stickers(_stickers_root(ctx), persona)
    if not catalog:
        msg = f"人设「{persona}」还没有表情包，管理员可在私聊用 `/存表情 标签` 添加。"
        return ToolResult(ok=True, data={"persona": persona, "tags": []}, display_text=msg, llm_summary=msg)
    summary = "、".join(f"{k}({len(v)})" for k, v in sorted(catalog.items()))
    text = f"🎭 人设「{persona}」表情包库（共 {len(catalog)} 个标签）：\n{summary}"
    return ToolResult(
        ok=True,
        data={"persona": persona, "tags": sorted(catalog.keys())},
        display_text=text,
        llm_summary=f"可用表情包标签：{', '.join(sorted(catalog.keys()))}",
    )


def _h_send_sticker(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    tag = str(args.get("tag") or ctx.raw_args).strip()
    persona = _current_persona(ctx)
    catalog = list_persona_stickers(_stickers_root(ctx), persona)
    avail = sorted(catalog.keys())
    if not tag:
        if not avail:
            msg = f"人设「{persona}」还没有表情包。"
        else:
            msg = f"可用表情包标签：{', '.join(avail)}"
        return ToolResult(ok=True, data={"persona": persona, "tags": avail}, display_text=msg, llm_summary=msg)
    picked = pick_sticker(_stickers_root(ctx), persona, tag)
    if picked is None:
        avail_note = f"；可用标签：{', '.join(avail)}" if avail else "（当前表情库为空）"
        return ToolResult(
            ok=False,
            display_text=f"人设「{persona}」里没找到「{tag}」表情包，发 `/stickers` 查看可用标签。",
            llm_summary=f"未找到标签「{tag}」对应的表情包{avail_note}",
            error="sticker_not_found",
        )
    pack, path = picked
    item = OutboundItem(
        kind="image",
        media_url=f"/wechat/agent/stickers/{pack}/{path.name}",
        media_file=f"{pack}_{path.name}",
    )
    return ToolResult(
        ok=True,
        data={"pack": pack, "file": path.name, "tag": tag},
        display_text="",
        llm_summary=f"已附带发送「{tag}」表情包（{pack}/{path.name}）",
        outbound_media=(item,),
    )


def _h_arm_save_sticker(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    tag = sanitize_tag(ctx.raw_args)
    if not tag:
        return ToolResult(ok=False, display_text="用法：/存表情 <标签>（随后发送图片或表情包即可入库）", error="invalid_tag")
    persona = _current_persona(ctx)
    key = pending_upload_key(ctx.scope.scope_id, ctx.actor.user_id)
    now = time.time()
    with ctx.db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO kv_state (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, json.dumps({"tag": tag, "persona": persona, "created_at": now}, ensure_ascii=False), now),
        )
    return ToolResult(
        ok=True,
        display_text=f"📸 请在 3 分钟内直接发一张图片或表情包，会自动存进人设「{persona}」的「{tag}」标签下！",
    )


def _h_delete_sticker(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    tag = sanitize_tag(ctx.raw_args)
    if not tag:
        return ToolResult(ok=False, display_text="用法：/删表情 <标签>", error="invalid_tag")
    persona = _current_persona(ctx)
    pack_dir = _stickers_root(ctx) / persona
    removed = 0
    if pack_dir.is_dir():
        for p in list(pack_dir.iterdir()):
            if p.is_file() and p.stem.split("_", 1)[0] == tag:
                p.unlink(missing_ok=True)
                removed += 1
    if removed == 0:
        return ToolResult(ok=False, display_text=f"人设「{persona}」下未找到标签「{tag}」。", error="not_found")
    return ToolResult(ok=True, display_text=f"已删除人设「{persona}」下标签「{tag}」的 {removed} 张表情包。")


def register_sticker_tools(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="list_stickers",
            commands=("/stickers", "/表情"),
            expose_to_llm=False,
            help_group="表情包",
            help_usage="/stickers",
            help_desc="查看当前人设可用表情包标签",
            handler=_h_list_stickers,
        )
    )
    registry.register(
        ToolSpec(
            name="send_sticker",
            commands=("/发表情",),
            expose_to_llm=True,
            help_group="表情包",
            help_usage="/发表情 <标签>",
            help_desc="发送指定标签的表情包",
            description="在回复中附带发送当前人设的表情包（不传 tag 或未命中时会返回可用标签列表）。",
            parameters_schema={
                "type": "object",
                "properties": {"tag": {"type": "string", "description": "可选：表情包标签，如 开心、害羞、惊讶；留空返回可用标签"}},
                "additionalProperties": False,
            },
            handler=_h_send_sticker,
        )
    )
    registry.register(
        ToolSpec(
            name="save_sticker",
            commands=("/存表情",),
            scopes=("dm",),
            admin_only=True,
            help_group="表情包",
            help_usage="/存表情 <标签>",
            help_desc="保存下一张发送的图片/表情包到当前人设库",
            handler=_h_arm_save_sticker,
        )
    )
    registry.register(
        ToolSpec(
            name="delete_sticker",
            commands=("/删表情",),
            scopes=("dm",),
            admin_only=True,
            help_group="表情包",
            help_usage="/删表情 <标签>",
            help_desc="删除当前人设下指定标签的表情包",
            handler=_h_delete_sticker,
        )
    )
