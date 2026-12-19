"""Commands for atomic reminders (/remind, /reminders, /delremind) and group automation (/日报, /插话, /自动摘要)."""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime, timedelta
from typing import Any

from wechat_agent.core.reminder_time import TZ_CN, next_monthly, repeat_label
from wechat_agent.core.tools import ToolContext, ToolRegistry, ToolSpec, member_access
from wechat_agent.types import ToolResult

_NUMBER = r"(?:\d{1,2}|[零一二两三四五六七八九十]{1,3})"
_CALENDAR = re.compile(
    rf"^(?:每个?月\s*(?:(?P<day>{_NUMBER})\s*[号日]|(?P<end>最后一天|底|末))"
    r"|每个?(?:周|星期|礼拜)\s*(?P<week>[一二三四五六日天1-7])"
    r"|(?P<other>每天|明天|今天))\s*"
)
_PERIOD = r"凌晨|早上|上午|中午|下午|傍晚|晚上"
_CLOCK = re.compile(
    rf"^(?:(?P<period>{_PERIOD})\s*)?(?P<hour>{_NUMBER})"
    rf"(?:[:：.](?P<minute>\d{{1,2}})(?!\d)|点(?:(?P<half>半)|(?P<part>{_NUMBER})分?)?)"
)
_DIGITS = "零一二三四五六七八九"


def _number(raw: str) -> int:
    if raw.isdecimal():
        return int(raw)
    raw = raw.replace("两", "二")
    if re.fullmatch("[一二三四五]?十[一二三四五六七八九]?", raw):
        tens, _, units = raw.partition("十")
        return 10 * _DIGITS.index(tens or "一") + _DIGITS.index(units or "零")
    return _DIGITS.find(raw) if len(raw) == 1 else -1


def _body(raw: str, provided: str | None) -> str:
    remaining = re.sub(r"^提醒(?:一下)?(?:大家|我们|我)?(?:一下)?\s*", "", raw.strip()).strip(" ，,：:")
    if provided is None:
        return remaining
    return "" if remaining else provided.strip()


def parse_reminder_spec(
    raw: str, *, now_dt: datetime | None = None, provided_content: str | None = None,
) -> tuple[float, str, str] | None:
    """Parse a tool/command argument. All wall clocks use Beijing time."""
    now = now_dt or datetime.now(TZ_CN)
    now = now.astimezone(TZ_CN) if now.tzinfo else now.replace(tzinfo=TZ_CN)
    s = raw.strip()
    relative = re.match(r"^(\d{1,6})\s*(分钟|分|小时|时)后\s*", s)
    if relative:
        content = _body(s[relative.end():], provided_content)
        value = int(relative[1])
        if not content or not value:
            return None
        delta = timedelta(minutes=value) if "分" in relative[2] else timedelta(hours=value)
        return (now + delta).timestamp(), "", content

    calendar = _CALENDAR.match(s)
    day = calendar["other"] if calendar else None
    if calendar:
        s = s[calendar.end():]
    clock = _CLOCK.match(s)
    if clock:
        hh = _number(clock["hour"])
        mm = 30 if clock["half"] else _number(clock["minute"] or clock["part"] or "0")
        period = clock["period"]
        if period in ("下午", "傍晚", "晚上") and 1 <= hh <= 11:
            hh += 12
        elif period == "中午" and 1 <= hh <= 5:
            hh += 12
        elif period == "凌晨" and hh == 12:
            hh = 0
        if not 0 <= hh <= 23 or not 0 <= mm <= 59:
            return None
        s = s[clock.end():]
    elif calendar and day not in ("今天", "明天") and not re.match(rf"(?:{_PERIOD}|\d|{_NUMBER}点)", s):
        hh, mm, period = 9, 0, None
    else:
        return None
    content = _body(s, provided_content)
    if not content:
        return None

    if calendar and (calendar["day"] or calendar["end"]):
        dom = "last" if calendar["end"] else str(_number(calendar["day"]))
        if dom != "last" and not 1 <= int(dom) <= 31:
            return None
        return next_monthly(now, dom, hh, mm).timestamp(), "monthly:" + dom, content

    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if calendar and calendar["week"]:
        token = calendar["week"].replace("天", "日")
        weekday = int(token) - 1 if token.isdecimal() else "一二三四五六日".index(token)
        target += timedelta(days=(weekday - now.weekday()) % 7)
        if target <= now:
            target += timedelta(days=7)
        return target.timestamp(), "weekly", content

    if day == "明天":
        target += timedelta(days=1)
    elif target <= now:
        # Preserve the existing afternoon interpretation of e.g. "5.30" at 16:00.
        pm = target + timedelta(hours=12)
        if day != "每天" and not period and 1 <= hh <= 11 and pm > now:
            target = pm
        else:
            target += timedelta(days=1)
    return target.timestamp(), "daily" if day == "每天" else "", content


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
    structured = ctx.source == "llm"
    raw_spec = when_arg if structured else ctx.raw_args
    parsed = parse_reminder_spec(raw_spec, provided_content=content_arg if structured else None)
    if parsed is None:
        msg = "请写清时间和事项，例如「30分钟后 喝水」「每周一 10:00 开会」「每个月4号提醒发月报」。"
        return ToolResult(ok=False, display_text=msg, llm_summary=msg, error="invalid_time")

    trigger_ts, repeat_spec, content = parsed
    # A model may repeat the same add call with a different call ID.
    # Key the requested schedule, never a moving "now + 5 minutes" timestamp.
    request_key = ""
    if ctx.event_id:
        key = [raw_spec.strip(), content]
        if repeat_spec:
            dt = datetime.fromtimestamp(trigger_ts, TZ_CN)
            key = [repeat_spec, dt.weekday() if repeat_spec == "weekly" else None, dt.strftime("%H:%M"), content]
        values = [ctx.scope.scope_id, ctx.actor.user_id, ctx.event_id, key]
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

    if (ctx.scope.scope_type == "group" and repeat_spec and not can_repeat
            and not member_access(ctx.db, ctx.scope, ctx.actor, "repeat_reminder")):
        msg = "本群还没向全员开放重复提醒。你可以设一次性提醒，或请管理员为你开通「重复提醒」权限。"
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
    dt = datetime.fromtimestamp(trigger_ts, TZ_CN)
    dt_str = dt.strftime("%Y-%m-%d %H:%M")
    label = repeat_label(repeat_spec, dt)
    rep_tag = f"（{label}，北京时间）" if label else ""
    msg = f"⏰ 已设定提醒 #{rid}：{dt_str}{rep_tag}\n内容：{content[:240]}"
    return ToolResult(ok=True, data={"id": rid, "trigger_at": trigger_ts, "repeat": label, "next_local": dt_str},
                      display_text=msg, llm_summary=msg)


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
        dt = datetime.fromtimestamp(float(r["trigger_at"]), TZ_CN)
        dt_str = dt.strftime("%m-%d %H:%M")
        label = repeat_label(r["repeat_spec"], dt)
        rep = f" [{label}]" if label else ""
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
        msg = f"已开启本群每日日报：每天 {new_val} 自动发送群报长图，按本群功能开关执行。"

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
                "管理当前会话的定时提醒。明确要求提醒时用 add，保留用户说的每天、每周、每月周期，勿自行换算成一次性日期。"
                "如「每个月4号提醒发月报」传 when=每月4号、content=发月报，周期未指定时刻默认为北京时间09:00。"
                "群内重复提醒由工具校验权限和名额。成功后按结果告知下次日期、时刻与周期，失败时说明原因。"
                "list=查看待触发提醒。delete=按编号取消提醒，群内普通成员仅可删自己的。"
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
                        "description": "add 时必填：时间表达式，如 30分钟后、明天 09:00、每天 20:30、每周一 10:00、每月4号、每月最后一天 18:00",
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
            help_desc="设定提醒（如 30分钟后、每周一 10:00、每月4号）",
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
            help_desc="配置本群每日群报长图",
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
