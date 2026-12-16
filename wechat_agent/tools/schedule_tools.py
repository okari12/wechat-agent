"""Commands for atomic reminders (/remind, /reminders, /delremind) and group automation (/日报, /插话, /自动摘要)."""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from wechat_agent.core.tools import ToolContext, ToolRegistry, ToolSpec
from wechat_agent.types import ToolResult

TZ_CN = timezone(timedelta(hours=8))


def parse_reminder_spec(raw: str, *, now_dt: datetime | None = None) -> tuple[float, str, str] | None:
    """Parse Chinese/simple reminder time + content -> `(trigger_ts, repeat_spec, content)`.

    Supports natural Chinese variants (with or without space):
    - `10分钟后 喝水` / `30分钟后喝水` / `2小时后 开会`
    - `明天 09:00 打卡` / `明天9点半开会` / `每天 20:30 刷题`
    - `20:30 刷题` / `5.30提醒我下班打卡` / `下午5点半下班打卡` / `今天17:30开会`
    """
    s = raw.strip()
    now = now_dt or datetime.now(TZ_CN)

    # Relative time: 10分钟后 / 2小时后 (space optional)
    m = re.match(r"^(\d+)\s*(分钟|分|小时|时)后\s*(.+)$", s)
    if m:
        val = int(m.group(1))
        unit = m.group(2)
        delta = timedelta(minutes=val) if "分" in unit else timedelta(hours=val)
        return (now + delta).timestamp(), "", m.group(3).strip()

    # Optional day/repeat prefix + optional period (上午/下午/晚上) + time (HH:MM / HH.MM / HH点半 / HH点MM) + content
    m = re.match(
        r"^(?:(每天|明天|今天)\s*)?"
        r"(?:(凌晨|早上|上午|中午|下午|傍晚|晚上)\s*)?"
        r"(\d{1,2})(?:[:：.](\d{1,2})|点(?:(半)|(\d{1,2})分?)?)\s*(.+)$",
        s,
    )
    if m:
        day_kw = m.group(1) or ""
        period = m.group(2) or ""
        hh = int(m.group(3))
        if m.group(4) is not None:
            mm = int(m.group(4))
        elif m.group(5) == "半":
            mm = 30
        elif m.group(6) is not None:
            mm = int(m.group(6))
        else:
            mm = 0
        content = m.group(7).strip()
        # Strip leading "提醒我" / "提醒大家" boilerplate if user wrote e.g. "5.30提醒我下班打卡"
        content = re.sub(r"^(?:提醒(?:我|大家|我们|一下)?)\s*", "", content) or content

        if period in ("下午", "傍晚", "晚上") and 1 <= hh <= 11:
            hh += 12
        elif period == "中午" and 1 <= hh <= 5:
            hh += 12

        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            return None

        if day_kw == "每天":
            target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            return target.timestamp(), "daily", content

        if day_kw == "明天":
            target = (now + timedelta(days=1)).replace(hour=hh, minute=mm, second=0, microsecond=0)
            return target.timestamp(), "", content

        # Today / unspecified day: if 1<=hh<=11 without explicit AM period and AM time already passed,
        # prefer today's PM (hh+12) when still in the future (e.g. at 16:15 saying "5.30" -> 17:30 today!)
        target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if target <= now:
            if not period and 1 <= hh <= 11:
                pm_target = now.replace(hour=hh + 12, minute=mm, second=0, microsecond=0)
                if pm_target > now:
                    return pm_target.timestamp(), "", content
            target += timedelta(days=1)
        return target.timestamp(), "", content

    return None


def _ensure_group_settings_row(ctx: ToolContext) -> None:
    with ctx.db.transaction() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO group_settings (scope_id, conversation_id, updated_at)
            VALUES (?, ?, ?)
            """,
            (ctx.scope.scope_id, ctx.scope.conversation_id, time.time()),
        )


def _reminder_limits(ctx: ToolContext) -> tuple[int, int]:
    """Return `(per_user_limit, per_group_limit)` for this scope."""
    if ctx.scope.scope_type != "group":
        return 50, 50
    with ctx.db.read() as conn:
        row = conn.execute(
            "SELECT reminder_user_limit, reminder_group_limit FROM group_settings WHERE scope_id = ?",
            (ctx.scope.scope_id,),
        ).fetchone()
    if row is None:
        return 3, 15
    return int(row["reminder_user_limit"]), int(row["reminder_group_limit"])


def _h_add_reminder(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    when_arg = str(args.get("when") or "").strip()
    content_arg = str(args.get("content") or "").strip()
    raw_spec = f"{when_arg} {content_arg}".strip() if (when_arg and content_arg) else ctx.raw_args
    parsed = parse_reminder_spec(raw_spec)
    if parsed is None:
        msg = "时间格式没识别出来～例如：「30分钟后 喝水」「明天 09:00 开会」「每天 20:30 刷题」"
        return ToolResult(ok=False, display_text=msg, llm_summary=msg, error="invalid_time")

    trigger_ts, repeat_spec, content = parsed
    # A model may repeat the same add call with a different call ID.
    # Key the requested schedule, never a moving "now + 5 minutes" timestamp.
    request_key = ""
    if ctx.event_id:
        values = [ctx.scope.scope_id, ctx.actor.user_id, ctx.event_id, raw_spec.strip()]
        request_key = hashlib.sha256(json.dumps(values).encode()).hexdigest()
    with ctx.db.transaction() as conn:
        if request_key:
            old = conn.execute("SELECT r.* FROM reminder_requests k JOIN reminders r ON k.reminder_id=r.id "
                               "WHERE k.request_key=? AND r.scope_id=? AND r.creator_id=?",
                               (request_key, ctx.scope.scope_id, ctx.actor.user_id)).fetchone()
            if old:
                if old["status"] != "active":
                    return ToolResult(ok=False, error="already_processed", display_text="该提醒已处理，未重复创建。")
                return _created(old["id"], old["trigger_at"], old["repeat_spec"], old["content"])
        result = _create_reminder(ctx, trigger_ts, repeat_spec, content)
        if result.ok and request_key:
            conn.execute("INSERT INTO reminder_requests VALUES(?,?)", (request_key, result.data["id"]))
        return result


def _create_reminder(ctx, trigger_ts, repeat_spec, content):
    can_repeat = ctx.actor.has_capability("repeat_reminder")

    if ctx.scope.scope_type == "group" and repeat_spec and not can_repeat:
        msg = "普通群友只能设一次性提醒哦，每天重复提醒需要「重复提醒」权限或管理员身份。"
        return ToolResult(ok=False, display_text=msg, llm_summary=msg, error="repeat_forbidden")

    if ctx.scope.scope_type == "group" and not can_repeat:
        user_lim, grp_lim = _reminder_limits(ctx)
        with ctx.db.read() as conn:
            u_cnt = conn.execute(
                "SELECT COUNT(*) FROM reminders WHERE scope_id = ? AND creator_id = ? AND status = 'active'",
                (ctx.scope.scope_id, ctx.actor.user_id),
            ).fetchone()[0]
            g_cnt = conn.execute(
                "SELECT COUNT(*) FROM reminders WHERE scope_id = ? AND status = 'active'",
                (ctx.scope.scope_id,),
            ).fetchone()[0]
        if u_cnt >= user_lim:
            msg = f"你在本群已有 {u_cnt} 条待触发提醒（上限 {user_lim} 条），先等触发或取消旧提醒再建吧。"
            return ToolResult(ok=False, display_text=msg, llm_summary=msg, error="user_limit_reached")
        if g_cnt >= grp_lim:
            msg = f"本群待触发提醒已达上限（{grp_lim} 条），请稍后再试。"
            return ToolResult(ok=False, display_text=msg, llm_summary=msg, error="group_limit_reached")

    now = time.time()
    with ctx.db.transaction() as conn:
        cur = conn.execute(
            """
            INSERT INTO reminders
                (scope_id, conversation_id, creator_id, creator_name, content, trigger_at, repeat_spec, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
            """,
            (
                ctx.scope.scope_id,
                ctx.scope.conversation_id,
                ctx.actor.user_id,
                ctx.actor.display_name,
                content[:240],
                trigger_ts,
                repeat_spec,
                now,
                now,
            ),
        )
        rid = int(cur.lastrowid)
    return _created(rid, trigger_ts, repeat_spec, content)


def _created(rid, trigger_ts, repeat_spec, content):
    dt_str = datetime.fromtimestamp(trigger_ts, TZ_CN).strftime("%Y-%m-%d %H:%M")
    rep_tag = "（每天重复）" if repeat_spec == "daily" else ""
    msg = f"⏰ 已设定提醒 #{rid}：{dt_str}{rep_tag}\n内容：{content[:240]}"
    return ToolResult(ok=True, data={"id": rid, "trigger_at": trigger_ts}, display_text=msg, llm_summary=msg)


def _h_list_reminders(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    with ctx.db.read() as conn:
        rows = conn.execute(
            """
            SELECT id, creator_name, content, trigger_at, repeat_spec
            FROM reminders
            WHERE scope_id = ? AND status = 'active'
            ORDER BY trigger_at ASC
            LIMIT 20
            """,
            (ctx.scope.scope_id,),
        ).fetchall()
    if not rows:
        msg = "当前会话没有待触发的提醒。"
        return ToolResult(ok=True, data={"reminders": []}, display_text=msg, llm_summary=msg)
    lines = ["⏰ 待触发提醒："]
    for r in rows:
        dt_str = datetime.fromtimestamp(float(r["trigger_at"]), TZ_CN).strftime("%m-%d %H:%M")
        rep = " [每天]" if r["repeat_spec"] == "daily" else ""
        who = f" ({r['creator_name']})" if (ctx.scope.scope_type == "group" and r["creator_name"]) else ""
        lines.append(f"#{r['id']} {dt_str}{rep}{who} — {r['content']}")
    text = "\n".join(lines)
    return ToolResult(ok=True, display_text=text, llm_summary=text)


def _h_del_reminder(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    raw = str(args.get("reminder_id") or ctx.raw_args).strip().lstrip("#")
    if not raw.isdigit():
        msg = "请提供要取消的提醒编号（可先查待触发提醒列表）。"
        return ToolResult(ok=False, display_text=msg, llm_summary=msg, error="invalid_id")
    rid = int(raw)
    with ctx.db.transaction() as conn:
        row = conn.execute(
            "SELECT creator_id FROM reminders WHERE id = ? AND scope_id = ? AND status = 'active'",
            (rid, ctx.scope.scope_id),
        ).fetchone()
        if row is None:
            msg = f"未找到编号 #{rid} 的活动提醒。"
            return ToolResult(ok=False, display_text=msg, llm_summary=msg, error="not_found")
        if not ctx.actor.is_admin and str(row["creator_id"]) != ctx.actor.user_id:
            msg = "只能取消你自己设定的提醒哦。"
            return ToolResult(ok=False, display_text=msg, llm_summary=msg, error="forbidden")
        conn.execute(
            "UPDATE reminders SET status = 'cancelled', updated_at = ? WHERE id = ?",
            (time.time(), rid),
        )
    msg = f"已取消提醒 #{rid}。"
    return ToolResult(ok=True, display_text=msg, llm_summary=msg)


def _h_digest_config(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    _ensure_group_settings_row(ctx)
    arg = ctx.raw_args.strip().lower()
    if not arg:
        with ctx.db.read() as conn:
            row = conn.execute(
                "SELECT digest_time FROM group_settings WHERE scope_id = ?", (ctx.scope.scope_id,)
            ).fetchone()
        cur = row["digest_time"] if row and row["digest_time"] else "已关闭"
        return ToolResult(ok=True, display_text=f"📰 本群每日日报时间：{cur}（用法：/日报 22:30 或 /日报 off）")

    if arg in ("off", "关闭", "0"):
        new_val = ""
        msg = "已关闭本群每日日报。"
    else:
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", arg)
        if not m or not (0 <= int(m.group(1)) <= 23 and 0 <= int(m.group(2)) <= 59):
            return ToolResult(ok=False, display_text="时间格式应为 HH:MM（如 `/日报 22:30`）或 `/日报 off`。", error="bad_time")
        new_val = f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"
        msg = f"已开启本群每日日报：每天 {new_val} 自动发送总结与词云。"

    with ctx.db.transaction() as conn:
        conn.execute(
            "UPDATE group_settings SET digest_time = ?, updated_at = ? WHERE scope_id = ?",
            (new_val, time.time(), ctx.scope.scope_id),
        )
    return ToolResult(ok=True, display_text=msg)


def _h_toggle_flag(ctx: ToolContext, col: str, label: str) -> ToolResult:
    _ensure_group_settings_row(ctx)
    arg = ctx.raw_args.strip().lower()
    if arg not in ("on", "off", "开", "关"):
        return ToolResult(ok=False, display_text=f"用法：/{label} on 或 /{label} off", error="bad_arg")
    enabled = 1 if arg in ("on", "开") else 0
    with ctx.db.transaction() as conn:
        conn.execute(
            f"UPDATE group_settings SET {col} = ?, updated_at = ? WHERE scope_id = ?",
            (enabled, time.time(), ctx.scope.scope_id),
        )
    state = "开启" if enabled else "关闭"
    return ToolResult(ok=True, display_text=f"已{state}本群「{label}」功能。")


def _h_reminder_unified(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    action = str(args.get("action") or "list").strip().lower()
    if action == "add":
        return _h_add_reminder(
            ctx,
            {"when": args.get("when") or "", "content": args.get("content") or ""},
        )
    if action == "list":
        return _h_list_reminders(ctx, {})
    if action == "delete":
        return _h_del_reminder(ctx, {"reminder_id": args.get("reminder_id")})
    return ToolResult(
        ok=False,
        display_text=f"不支持的提醒操作：{action}",
        llm_summary=f"无效 action={action}，可选：add / list / delete",
        error="invalid_action",
    )


def register_schedule_tools(registry: ToolRegistry) -> None:
    specs = (
        ToolSpec(
            name="reminder",
            expose_to_llm=True,
            description=(
                "管理当前会话的定时提醒：add=新增提醒（支持 '30分钟后'/'2小时后'/'明天 09:00'/'20:30'/'每天 20:30'）；"
                "list=查看待触发提醒；delete=按编号取消提醒（群内普通成员仅可设一次性提醒且仅可删自己的）。"
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["add", "list", "delete"],
                        "description": "操作类型",
                    },
                    "when": {
                        "type": "string",
                        "description": "add 时必填：时间表达式，如 '30分钟后' / '明天 09:00' / '20:30'",
                    },
                    "content": {
                        "type": "string",
                        "description": "add 时必填：提醒事项内容",
                    },
                    "reminder_id": {
                        "type": "integer",
                        "description": "delete 时必填：提醒编号",
                    },
                },
                "required": ["action"],
                "additionalProperties": False,
            },
            handler=_h_reminder_unified,
        ),
        ToolSpec(
            name="add_reminder",
            commands=("/提醒", "/remind"),
            expose_to_llm=False,
            help_group="提醒",
            help_usage="/提醒 <时间> <内容>",
            help_desc="设定定时提醒（如 30分钟后 / 明天 09:00）",
            handler=_h_add_reminder,
        ),
        ToolSpec(
            name="list_reminders",
            commands=("/提醒列表", "/reminders"),
            expose_to_llm=False,
            help_group="提醒",
            help_usage="/提醒列表",
            help_desc="查看当前会话的待触发提醒",
            handler=_h_list_reminders,
        ),
        ToolSpec(
            name="delete_reminder",
            commands=("/删提醒", "/delremind"),
            expose_to_llm=False,
            help_group="提醒",
            help_usage="/删提醒 <编号>",
            help_desc="取消指定编号的提醒（普通群友仅可删自己的）",
            handler=_h_del_reminder,
        ),
        ToolSpec(
            name="group_digest",
            commands=("/日报",),
            scopes=("group",),
            admin_only=True,
            expose_to_llm=False,
            allow_llm_for_admin=False,
            help_group="管理",
            help_usage="/日报 HH:MM|off",
            help_desc="配置本群每日自动总结+词云日报",
            description="超级管理员专用：设置本群每天自动发总结+词云的时刻（HH:MM）或传 off 关闭。",
            parameters_schema={
                "type": "object",
                "properties": {"time_spec": {"type": "string", "description": "HH:MM 或 off"}},
                "required": ["time_spec"],
                "additionalProperties": False,
            },
            handler=lambda ctx, a: _h_digest_config(
                ToolContext(**{**ctx.__dict__, "raw_args": str(a.get("time_spec") or ctx.raw_args)}),
                a,
            ),
        ),
        ToolSpec(
            name="group_chime",
            commands=("/插话", "/复读"),
            scopes=("group",),
            admin_only=True,
            expose_to_llm=False,
            allow_llm_for_admin=False,
            help_group="管理",
            help_usage="/插话 on|off",
            help_desc="开关本群复读接梗（≥3人连续复读交由Agent临场决定是否接话）",
            description="超级管理员专用：开启或关闭本群复读接梗功能（开启后当3个及以上不同群友连续复读同一句话时，交由读空气决策层与Agent临场决定是否自然玩梗，不再发硬编码台词）。",
            parameters_schema={
                "type": "object",
                "properties": {"enabled": {"type": "boolean"}},
                "required": ["enabled"],
                "additionalProperties": False,
            },
            handler=lambda ctx, a: _h_toggle_flag(
                ToolContext(
                    **{
                        **ctx.__dict__,
                        "raw_args": ("on" if a["enabled"] else "off") if "enabled" in a else ctx.raw_args,
                    }
                ),
                "chime_enabled",
                "插话",
            ),
        ),
        ToolSpec(
            name="group_proactive",
            commands=("/冒泡", "/潜水冒泡"),
            scopes=("group",),
            admin_only=True,
            expose_to_llm=False,
            allow_llm_for_admin=False,
            help_group="管理",
            help_usage="/冒泡 on|off",
            help_desc="开关本群低频潜水冒泡（群聊热闹时由读空气层决定是否偶尔插一句）",
            description="超级管理员专用：开启或关闭本群低频潜水冒泡模式（默认关闭；开启后群里积累一定条数新聊天且冷却结束后，由读空气决策层判断是否偶尔自然插一句）。",
            parameters_schema={
                "type": "object",
                "properties": {"enabled": {"type": "boolean"}},
                "required": ["enabled"],
                "additionalProperties": False,
            },
            handler=lambda ctx, a: _h_toggle_flag(
                ToolContext(
                    **{
                        **ctx.__dict__,
                        "raw_args": ("on" if a["enabled"] else "off") if "enabled" in a else ctx.raw_args,
                    }
                ),
                "proactive_enabled",
                "冒泡",
            ),
        ),
        ToolSpec(
            name="group_auto_url",
            commands=("/自动摘要",),
            scopes=("group",),
            admin_only=True,
            expose_to_llm=False,
            allow_llm_for_admin=False,
            help_group="管理",
            help_usage="/自动摘要 on|off",
            help_desc="开关本群发链接自动速读摘要",
            description="超级管理员专用：开启或关闭本群发链接自动速读摘要。",
            parameters_schema={
                "type": "object",
                "properties": {"enabled": {"type": "boolean"}},
                "required": ["enabled"],
                "additionalProperties": False,
            },
            handler=lambda ctx, a: _h_toggle_flag(
                ToolContext(
                    **{
                        **ctx.__dict__,
                        "raw_args": ("on" if a["enabled"] else "off") if "enabled" in a else ctx.raw_args,
                    }
                ),
                "auto_url_summary",
                "自动摘要",
            ),
        ),
        ToolSpec(
            name="group_free_reply",
            commands=("/免艾特", "/免@", "/free"),
            scopes=("group",),
            admin_only=True,
            expose_to_llm=False,
            allow_llm_for_admin=False,
            help_group="管理",
            help_usage="/免艾特 on|off",
            help_desc="开关本群免@自动回复模式（适合小群）",
            description="超级管理员专用：开启或关闭本群免@自动回复模式（开启后本群说话不用每次@机器人也会自动回复；关闭后恢复需@或叫名字触发）。",
            parameters_schema={
                "type": "object",
                "properties": {"enabled": {"type": "boolean"}},
                "required": ["enabled"],
                "additionalProperties": False,
            },
            handler=lambda ctx, a: _h_toggle_flag(
                ToolContext(
                    **{
                        **ctx.__dict__,
                        "raw_args": ("on" if a["enabled"] else "off") if "enabled" in a else ctx.raw_args,
                    }
                ),
                "free_reply",
                "免艾特",
            ),
        ),
    )
    for s in specs:
        registry.register(s)
