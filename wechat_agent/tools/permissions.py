"""Super-admin-only permission delegation and dynamic group policy tools.

Security invariant:
- Every tool here is `admin_only=True` (`actor.is_admin` == `WECHAT_ADMIN_ID`).
- Granted members (even `group_mod`) NEVER see these tools and CANNOT re-delegate
  permissions to anyone else or modify group limits/policies.
"""

from __future__ import annotations

import json
import time
from typing import Any

from wechat_agent.core.tools import ToolContext, ToolRegistry, ToolSpec, get_disabled_tools
from wechat_agent.types import ToolResult

CAPABILITY_ALIASES: dict[str, str] = {
    "manage_quotes": "manage_quotes",
    "管理金句": "manage_quotes",
    "删金句": "manage_quotes",
    "manage_memory": "manage_memory",
    "管理记忆": "manage_memory",
    "管理群记忆": "manage_memory",
    "记人": "manage_memory",
    "repeat_reminder": "repeat_reminder",
    "重复提醒": "repeat_reminder",
    "no_cooldown": "no_cooldown",
    "免冷却": "no_cooldown",
    "group_mod": "group_mod",
    "群小管": "group_mod",
    "小管": "group_mod",
    "群管理": "group_mod",
}

CAPABILITY_LABELS: dict[str, str] = {
    "manage_quotes": "管理金句",
    "manage_memory": "管理群记忆",
    "repeat_reminder": "重复提醒/不限条数",
    "no_cooldown": "免冷却限流",
    "group_mod": "群小管（含金句/记忆/重复提醒/免冷却，不可转授）",
}

FEATURE_ALIASES: dict[str, str] = {
    "词云": "group_wordcloud",
    "group_wordcloud": "group_wordcloud",
    "总结": "group_summary",
    "group_summary": "group_summary",
    "榜单": "group_stats",
    "group_stats": "group_stats",
    "画像": "member_profile",
    "member_profile": "member_profile",
    "金句": "random_quote",
    "录金句": "save_quote",
    "save_quote": "save_quote",
    "运势": "daily_fortune",
    "daily_fortune": "daily_fortune",
    "海龟汤": "turtle_soup",
    "turtle_soup": "turtle_soup",
    "摘要": "read_url",
    "网页摘要": "read_url",
    "read_url": "read_url",
    "url_summary": "url_summary",
    "搜索": "web_search",
    "联网搜索": "web_search",
    "web_search": "web_search",
    "自动记忆": "memory",
    "记忆": "memory",
    "memory": "memory",
    "save_self_preference": "save_self_preference",
    "提醒": "reminder",
    "reminder": "reminder",
    "add_reminder": "add_reminder",
    "表情包": "send_sticker",
    "send_sticker": "send_sticker",
}


def _normalize_capability(raw: str) -> str | None:
    s = raw.strip()
    if not s:
        return None
    if s in CAPABILITY_ALIASES:
        return CAPABILITY_ALIASES[s]
    low = s.lower()
    if low in CAPABILITY_ALIASES:
        return CAPABILITY_ALIASES[low]
    if low in FEATURE_ALIASES:
        return f"tool:{FEATURE_ALIASES[low]}"
    if s in FEATURE_ALIASES:
        return f"tool:{FEATURE_ALIASES[s]}"
    if low.startswith("tool:"):
        return low
    return None


def _ensure_group_settings(ctx: ToolContext) -> None:
    with ctx.db.transaction() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO group_settings (scope_id, conversation_id, updated_at) VALUES (?, ?, ?)",
            (ctx.scope.scope_id, ctx.scope.conversation_id, time.time()),
        )


def _h_grant_permission(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    target = str(args.get("target") or "").strip()
    cap_raw = str(args.get("capability") or "").strip()
    if not target and ctx.raw_args:
        parts = ctx.raw_args.split(None, 1)
        if len(parts) == 2:
            target, cap_raw = parts[0].strip(), parts[1].strip()
    if not target or not cap_raw:
        return ToolResult(
            ok=False,
            display_text="用法：`/赋权 <群友昵称> <权限名>`（权限：管理金句 / 管理记忆 / 重复提醒 / 免冷却 / 群小管）",
            llm_summary="缺少目标群友或权限名",
            error="invalid_args",
        )

    cap = _normalize_capability(cap_raw)
    if cap is None:
        return ToolResult(
            ok=False,
            display_text=f"未识别权限「{cap_raw}」，可选：管理金句、管理记忆、重复提醒、免冷却、群小管。",
            llm_summary=f"无效权限名：{cap_raw}",
            error="invalid_capability",
        )

    match, candidates = ctx.memory.resolve_member(target)
    if match is None:
        if len(candidates) > 1:
            names = "、".join(f"{n}({u})" for u, n in candidates[:5])
            msg = f"匹配到多位重名群友：{names}，请指明具体哪位。"
        else:
            msg = f"本群暂未记录过「{target}」的发言，等 TA 发句话后再授权。"
        return ToolResult(ok=False, display_text=msg, llm_summary=msg, error="member_not_resolved")

    uid, name = match
    with ctx.db.transaction() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO member_grants (scope_id, user_id, capability, granted_by, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (ctx.scope.scope_id, uid, cap, ctx.actor.user_id, time.time()),
        )

    label = CAPABILITY_LABELS.get(cap, cap)
    msg = f"✅ 已在本群授予「{name}」权限：{label}（仅限本群生效，且不可转授他人）"
    return ToolResult(ok=True, data={"user_id": uid, "name": name, "capability": cap}, display_text=msg, llm_summary=msg)


def _h_revoke_permission(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    target = str(args.get("target") or "").strip()
    cap_raw = str(args.get("capability") or "all").strip()
    if not target and ctx.raw_args:
        parts = ctx.raw_args.split(None, 1)
        target = parts[0].strip()
        cap_raw = parts[1].strip() if len(parts) > 1 else "all"
    if not target:
        return ToolResult(ok=False, display_text="用法：`/收权 <群友昵称> [权限名|all]`", error="invalid_args")

    match, _ = ctx.memory.resolve_member(target)
    if match is None:
        msg = f"本群未找到「{target}」。"
        return ToolResult(ok=False, display_text=msg, llm_summary=msg, error="member_not_found")
    uid, name = match

    with ctx.db.transaction() as conn:
        if cap_raw.lower() in ("all", "全部", "所有", ""):
            cur = conn.execute(
                "DELETE FROM member_grants WHERE scope_id = ? AND user_id = ?",
                (ctx.scope.scope_id, uid),
            )
            desc = "全部本群权限"
        else:
            cap = _normalize_capability(cap_raw)
            if cap is None:
                return ToolResult(ok=False, display_text=f"未识别权限「{cap_raw}」。", error="invalid_capability")
            cur = conn.execute(
                "DELETE FROM member_grants WHERE scope_id = ? AND user_id = ? AND capability = ?",
                (ctx.scope.scope_id, uid, cap),
            )
            desc = CAPABILITY_LABELS.get(cap, cap)

    if cur.rowcount <= 0:
        msg = f"「{name}」在本群本来就没有该权限。"
        return ToolResult(ok=True, display_text=msg, llm_summary=msg)
    msg = f"✅ 已收回「{name}」的{desc}。"
    return ToolResult(ok=True, data={"user_id": uid, "removed": cur.rowcount}, display_text=msg, llm_summary=msg)


def _h_list_permissions(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    with ctx.db.read() as conn:
        rows = conn.execute(
            "SELECT user_id, capability FROM member_grants WHERE scope_id = ? ORDER BY user_id, capability",
            (ctx.scope.scope_id,),
        ).fetchall()
    if not rows:
        msg = "本群目前没有额外赋权记录（仅超级管理员拥有管理权限）。"
        return ToolResult(ok=True, data={"grants": {}}, display_text=msg, llm_summary=msg)

    by_user: dict[str, list[str]] = {}
    for r in rows:
        uid = str(r["user_id"])
        cap = str(r["capability"])
        by_user.setdefault(uid, []).append(CAPABILITY_LABELS.get(cap, cap))

    lines = ["🔐 本群已授权成员列表（均不可二次转授）："]
    for uid, caps in by_user.items():
        name = ctx.memory.get_member_name(uid)
        lines.append(f"- {name}：{'、'.join(caps)}")
    text = "\n".join(lines)
    return ToolResult(ok=True, data={"grants": by_user}, display_text=text, llm_summary=text)


def _h_update_group_policy(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    _ensure_group_settings(ctx)
    bounds: dict[str, tuple[float, float, str]] = {
        "reminder_user_limit": (1, 20, "每人提醒上限"),
        "reminder_group_limit": (5, 100, "全群提醒上限"),
        "auto_memory_user_limit": (0, 30, "每人自动特征上限"),
        "cooldown_s": (0, 120, "回复冷却秒数"),
        "hourly_cap": (5, 200, "每小时回复上限"),
    }
    key_aliases: dict[str, str] = {
        "reminder_user_limit": "reminder_user_limit",
        "每人提醒上限": "reminder_user_limit",
        "提醒上限": "reminder_user_limit",
        "reminder_group_limit": "reminder_group_limit",
        "全群提醒上限": "reminder_group_limit",
        "auto_memory_user_limit": "auto_memory_user_limit",
        "每人自动特征上限": "auto_memory_user_limit",
        "自动记忆上限": "auto_memory_user_limit",
        "cooldown_s": "cooldown_s",
        "冷却": "cooldown_s",
        "冷却秒数": "cooldown_s",
        "hourly_cap": "hourly_cap",
        "小时上限": "hourly_cap",
    }
    parsed_args = dict(args)
    if not parsed_args and ctx.raw_args:
        for tok in ctx.raw_args.split():
            if "=" in tok:
                k_raw, v_raw = tok.split("=", 1)
                col = key_aliases.get(k_raw.strip()) or key_aliases.get(k_raw.strip().lower())
                if col:
                    try:
                        parsed_args[col] = float(v_raw) if col == "cooldown_s" else int(v_raw)
                    except ValueError:
                        return ToolResult(ok=False, display_text=f"参数值无效：{tok}", error="invalid_args")
        if not parsed_args:
            parts = ctx.raw_args.split()
            if len(parts) == 2:
                col = key_aliases.get(parts[0].strip()) or key_aliases.get(parts[0].strip().lower())
                if col:
                    try:
                        parsed_args[col] = float(parts[1]) if col == "cooldown_s" else int(parts[1])
                    except ValueError:
                        return ToolResult(ok=False, display_text=f"参数值无效：{parts[1]}", error="invalid_args")

    updates: dict[str, Any] = {}
    notes: list[str] = []
    for col, (lo, hi, label) in bounds.items():
        if col in parsed_args and parsed_args[col] is not None:
            val = float(parsed_args[col]) if col == "cooldown_s" else int(parsed_args[col])
            if not (lo <= val <= hi):
                msg = f"{label} 超出安全范围（允许 {lo} ~ {hi}）。"
                return ToolResult(ok=False, display_text=msg, llm_summary=msg, error="out_of_bounds")
            updates[col] = val
            notes.append(f"{label} → {val}")

    if not updates:
        with ctx.db.read() as conn:
            row = dict(
                conn.execute("SELECT * FROM group_settings WHERE scope_id = ?", (ctx.scope.scope_id,)).fetchone()
            )
        disabled = sorted(get_disabled_tools(ctx.db, ctx.scope))
        msg = (
            f"⚙️ 本群当前策略：\n"
            f"- 每人提醒上限：{row['reminder_user_limit']} 条 | 全群上限：{row['reminder_group_limit']} 条\n"
            f"- 每人自动特征上限：{row['auto_memory_user_limit']} 条\n"
            f"- 冷却秒数：{row['cooldown_s'] if row['cooldown_s'] >= 0 else '默认'} | 小时上限：{row['hourly_cap'] if row['hourly_cap'] >= 0 else '默认'}\n"
            f"- 已关闭功能：{', '.join(disabled) if disabled else '无'}"
        )
        return ToolResult(ok=True, data=row, display_text=msg, llm_summary=msg)

    set_clause = ", ".join(f"{k} = ?" for k in updates) + ", updated_at = ?"
    params = list(updates.values()) + [time.time(), ctx.scope.scope_id]
    with ctx.db.transaction() as conn:
        conn.execute(f"UPDATE group_settings SET {set_clause} WHERE scope_id = ?", params)

    msg = "✅ 已更新本群策略：" + "；".join(notes)
    return ToolResult(ok=True, data=updates, display_text=msg, llm_summary=msg)


def _h_toggle_group_feature(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    _ensure_group_settings(ctx)
    feat_raw = str(args.get("feature") or "").strip()
    enabled_val = args.get("enabled")
    if not feat_raw and ctx.raw_args:
        parts = ctx.raw_args.split(None, 1)
        if len(parts) == 2:
            feat_raw = parts[0].strip()
            enabled_val = parts[1].strip().lower() in ("on", "开", "开启", "true", "1")
    if not feat_raw or enabled_val is None:
        return ToolResult(ok=False, display_text="用法：`/功能开关 <功能名> on|off`（如 `/功能开关 海龟汤 off`）", error="invalid_args")

    tool_name = FEATURE_ALIASES.get(feat_raw) or FEATURE_ALIASES.get(feat_raw.lower())
    if not tool_name:
        return ToolResult(
            ok=False,
            display_text=f"未找到可开关的功能「{feat_raw}」，支持：词云、总结、榜单、画像、金句、运势、海龟汤、摘要、搜索、提醒、表情包。",
            llm_summary=f"未识别功能：{feat_raw}",
            error="unknown_feature",
        )

    disabled = get_disabled_tools(ctx.db, ctx.scope)
    if bool(enabled_val):
        disabled.discard(tool_name)
        verb = "开启"
    else:
        disabled.add(tool_name)
        verb = "关闭"

    with ctx.db.transaction() as conn:
        conn.execute(
            "UPDATE group_settings SET disabled_tools_json = ?, updated_at = ? WHERE scope_id = ?",
            (json.dumps(sorted(disabled), ensure_ascii=False), time.time(), ctx.scope.scope_id),
        )
    msg = f"✅ 已在本群{verb}「{feat_raw}」（{tool_name}）功能。"
    return ToolResult(ok=True, data={"feature": tool_name, "enabled": bool(enabled_val)}, display_text=msg, llm_summary=msg)


def register_permission_tools(registry: ToolRegistry) -> None:
    specs = (
        ToolSpec(
            name="grant_permission",
            commands=("/赋权",),
            scopes=("group",),
            admin_only=True,
            expose_to_llm=False,
            allow_llm_for_admin=False,
            help_group="管理",
            help_usage="/赋权 <昵称> <权限>",
            help_desc="授予群友本群权限（不可二次转授）",
            description="超级管理员专用：授予本群某位群友特定权限（管理金句/管理记忆/重复提醒/免冷却/群小管，或某个具体功能名）。被授权人不可再转授给他人。",
            parameters_schema={
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "群友昵称或 wxid"},
                    "capability": {
                        "type": "string",
                        "description": "权限名：管理金句 / 管理记忆 / 重复提醒 / 免冷却 / 群小管，或功能名如 搜索",
                    },
                },
                "required": ["target", "capability"],
                "additionalProperties": False,
            },
            handler=_h_grant_permission,
        ),
        ToolSpec(
            name="revoke_permission",
            commands=("/收权",),
            scopes=("group",),
            admin_only=True,
            expose_to_llm=False,
            allow_llm_for_admin=False,
            help_group="管理",
            help_usage="/收权 <昵称> [权限|all]",
            help_desc="收回群友在本群的已授权限",
            description="超级管理员专用：收回本群某位群友的指定权限或全部权限。",
            parameters_schema={
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "群友昵称或 wxid"},
                    "capability": {"type": "string", "description": "权限名，不填或填 all 表示收回全部"},
                },
                "required": ["target"],
                "additionalProperties": False,
            },
            handler=_h_revoke_permission,
        ),
        ToolSpec(
            name="list_permissions",
            commands=("/权限",),
            scopes=("group",),
            admin_only=True,
            expose_to_llm=False,
            allow_llm_for_admin=False,
            help_group="管理",
            help_usage="/权限",
            help_desc="查看本群所有已授权成员",
            description="超级管理员专用：查看本群当前有哪些成员被授予了哪些权限。",
            parameters_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=_h_list_permissions,
        ),
        ToolSpec(
            name="update_group_policy",
            commands=("/策略",),
            scopes=("group",),
            admin_only=True,
            expose_to_llm=False,
            allow_llm_for_admin=False,
            help_group="管理",
            help_usage="/策略",
            help_desc="查看或口头修改本群提醒上限/记忆上限/冷却等策略",
            description=(
                "超级管理员专用：查看或部分修改本群策略。所有参数均为可选，只需传入用户明确要求修改的字段，"
                "未传入的字段会自动保持原值不变；全部不传则返回当前策略。"
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "reminder_user_limit": {"type": ["integer", "null"], "description": "可选：普通群友每人待触发提醒上限 (1-20)，不改则省略"},
                    "reminder_group_limit": {"type": ["integer", "null"], "description": "可选：本群总待触发提醒上限 (5-100)，不改则省略"},
                    "auto_memory_user_limit": {"type": ["integer", "null"], "description": "可选：每人自动记住特征条数上限 (0-30, 0表示关闭)，不改则省略"},
                    "cooldown_s": {"type": ["number", "null"], "description": "可选：本群普通群友回复冷却秒数 (0-120)，不改则省略"},
                    "hourly_cap": {"type": ["integer", "null"], "description": "可选：本群每小时普通群友回复上限 (5-200)，不改则省略"},
                },
                "additionalProperties": False,
            },
            handler=_h_update_group_policy,
        ),
        ToolSpec(
            name="toggle_group_feature",
            commands=("/功能开关",),
            scopes=("group",),
            admin_only=True,
            expose_to_llm=False,
            allow_llm_for_admin=False,
            help_group="管理",
            help_usage="/功能开关 <功能名> on|off",
            help_desc="按群开启或关闭指定功能（如词云/海龟汤/搜索）",
            description="超级管理员专用：在本群动态开启或关闭某项功能（如词云、总结、榜单、画像、金句、运势、海龟汤、摘要、搜索、提醒、表情包）。",
            parameters_schema={
                "type": "object",
                "properties": {
                    "feature": {"type": "string", "description": "功能名，如 海龟汤 / 词云 / 搜索 / 提醒"},
                    "enabled": {"type": "boolean", "description": "true 开启，false 关闭"},
                },
                "required": ["feature", "enabled"],
                "additionalProperties": False,
            },
            handler=_h_toggle_group_feature,
        ),
    )
    for s in specs:
        registry.register(s)
