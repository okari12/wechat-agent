"""Translate verified local-calendar rules. Never regenerate an already-queued occurrence."""

import re

from ..contracts import Job, Rejected, encode, identifier
from ..scheduling import jobs, triggers
from ..scheduling import policy as schedule_policy
from ..scheduling.calendar import Rule, local
from .dispatch import job_id
from .history import millis


def rule_at(when, spec):
    if not spec:
        return triggers.Once(when)
    clock = local(when)
    if spec == "daily":
        rule = Rule("daily", clock.hour, clock.minute)
    elif spec == "weekly":
        rule = Rule("weekly", clock.hour, clock.minute, weekday=clock.isoweekday())
    elif match := re.fullmatch(r"monthly:(last|[1-9]|[12][0-9]|3[01])", spec):
        day = match[1]
        rule = Rule("monthly", clock.hour, clock.minute, day=day if day == "last" else int(day))
    else:
        raise Rejected("unknown_schedule")
    if rule.next_after(when - 1) != when:
        raise Rejected("calendar_mismatch")
    return rule


def _plan(t, row, key, blocked, enabled):
    actor = identifier(row["creator_id"])
    if (
        row["conversation_id"] != t.scope.peer
        or t.scope.kind == "dm"
        and actor != t.scope.peer
        or row["status"] not in ("active", "cancelled", "fired")
    ):
        raise Rejected("invalid_schedule")
    text = row["content"]
    if not 1 <= len(text.strip()) <= 200 or any(ord(c) < 32 for c in text) or "@" in text:
        raise Rejected("invalid_reminder")
    at = millis(row["trigger_at"])
    rule = rule_at(at, row["repeat_spec"]).fields()
    state, outcome = "active", "imported"
    if row["status"] != "active":
        state, outcome = "cancelled", row["status"]
    else:
        try:
            if not enabled:
                raise Rejected("disabled_scope")
            if key in blocked:
                raise Rejected("previous_delivery")
            if at <= t.now:
                raise Rejected("overdue")
            schedule_policy.permit(t.db, t.s, actor, "", t.scope.kind, rule, "")
            schedule_policy.capacity(t.db, t.s, actor)
            jobs._unique(t.db, t.s, actor, Job(key, 1, rule, text.strip(), "", "text", at, state))
        except Rejected as error:
            state, outcome = "paused", "held:" + str(error)
    t.db.execute(
        "INSERT INTO jobs(s,id,owner,rule,text,period,format,next_at,state) VALUES(?,?,?,?,?,'','text',?,?)",
        (t.s, key, actor, encode(rule), text.strip(), at, state),
    )
    return outcome


def transfer(t, blocked, enabled):
    for row in t.source.execute("SELECT * FROM reminders WHERE scope_id=? ORDER BY id", (t.old,)):
        rid = row["id"]
        key = job_id(t.s, rid)
        try:
            outcome = _plan(t, row, key, blocked, enabled)
        except Rejected as error:
            outcome, key = "held:" + str(error), ""
        t.note("reminders", rid, row, key, outcome)
    for row in t.source.execute(
        "SELECT q.* FROM reminder_requests q JOIN reminders r ON q.reminder_id=r.id WHERE r.scope_id=?", (t.old,)
    ):
        key = job_id(t.s, row["reminder_id"])
        t.note("reminder_requests", row["request_key"], row, key, "reserved")
