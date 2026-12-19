"""Keep final reminder confirmations aligned with verified, scoped creation outcomes."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from wechat_agent.core.reminder_time import TZ_CN, repeat_label
from wechat_agent.storage.db import Database
from wechat_agent.types import Actor, Scope

FAILED_NOTICE = "提醒创建失败，未能设置这条提醒，请稍后重试。"
EXCEPTION_NOTICE = "提醒创建失败：执行过程中出现异常，目前无法确认这条提醒是否设置，请查看提醒列表后再试。"
UNCONFIRMED_NOTICE = "提醒创建结果不确定，目前无法确认这条提醒是否设置，请查看提醒列表后再试。"
_REMINDER_ID = re.compile(r"#(\d+)")


@dataclass(frozen=True)
class ReminderAttempt:
    executed: bool
    authorized: bool
    ok: bool
    error: str
    result_data: dict[str, Any] | None
    result_summary: str


def is_add_attempt(tool_name: str, arguments: dict[str, Any]) -> bool:
    if tool_name == "add_reminder":
        return True
    if tool_name != "reminder":
        return False
    return str(arguments.get("action") or "list").strip().lower() == "add"


def _active_row(attempt: ReminderAttempt, db: Database, scope: Scope, actor: Actor) -> dict[str, Any] | None:
    if not (attempt.executed and attempt.authorized and attempt.ok and not attempt.error):
        return None
    data = attempt.result_data if isinstance(attempt.result_data, dict) else {}
    rid = data.get("id")
    if isinstance(rid, str) and rid.isdigit():
        rid = int(rid)
    if not isinstance(rid, int):
        match = _REMINDER_ID.search(attempt.result_summary or "")
        rid = int(match.group(1)) if match else None
    if rid is None:
        return None
    with db.read() as conn:
        row = conn.execute(
            "SELECT id, content, trigger_at, repeat_spec FROM reminders "
            "WHERE id=? AND scope_id=? AND creator_id=? AND status='active'",
            (rid, scope.scope_id, actor.user_id),
        ).fetchone()
    return dict(row) if row is not None else None


def _confirmation(row: dict[str, Any]) -> str:
    dt = datetime.fromtimestamp(float(row["trigger_at"]), TZ_CN)
    label = repeat_label(str(row["repeat_spec"] or ""), dt)
    rep = f"（{label}，北京时间）" if label else ""
    return f"⏰ 已设定提醒 #{row['id']}：{dt.strftime('%Y-%m-%d %H:%M')}{rep}\n内容：{row['content']}"


def reconcile_reminder_reply(
    final_text: str,
    attempts: list[ReminderAttempt],
    db: Database,
    scope: Scope,
    actor: Actor,
) -> str:
    """Replace unverified claims after reminder add attempts; unrelated tool failures never enter here."""
    if not attempts:
        return final_text
    rows: list[dict[str, Any]] = []
    seen: set[int] = set()
    had_exception = False
    had_unconfirmed = False
    for attempt in attempts:
        if attempt.error.startswith("tool_exception:"):
            had_exception = True
            continue
        if attempt.executed and attempt.ok and not attempt.error:
            row = _active_row(attempt, db, scope, actor)
            if row is None:
                had_unconfirmed = True
            elif int(row["id"]) not in seen:
                seen.add(int(row["id"]))
                rows.append(row)
    if rows:
        return "\n".join(_confirmation(row) for row in rows)
    if had_exception:
        return EXCEPTION_NOTICE
    if had_unconfirmed:
        return UNCONFIRMED_NOTICE
    return FAILED_NOTICE
