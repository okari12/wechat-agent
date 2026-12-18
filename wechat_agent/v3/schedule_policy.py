"""A single authorization and quota policy for creation, editing and dispatch."""
from __future__ import annotations

from . import features
from .contracts import Rejected
from .storage import capabilities, policy


def limits(db, s):
    row = db.execute("SELECT per_member,per_scope,min_interval FROM schedule_settings WHERE s=?", (s,)).fetchone()
    return dict(row) if row else dict(per_member=5, per_scope=15, min_interval=15)


def status(db, s):
    policy(db, s)
    used = db.execute("SELECT count(*) FROM open_jobs WHERE s=?", (s,)).fetchone()[0]
    return {**limits(db, s), "used": used}


def configure(db, s, *, per_member, per_scope, min_interval):
    policy(db, s)
    if (any(type(n) is not int for n in (per_member, per_scope, min_interval))
            or not 1 <= per_member <= min(15, per_scope) or per_scope > 500
            or not 5 <= min_interval <= 1440):
        raise Rejected("invalid_schedule_policy")
    db.execute("INSERT OR REPLACE INTO schedule_settings VALUES(?,?,?,?)", (s, per_member, per_scope, min_interval))
    db.execute("UPDATE jobs SET state='paused',revision=revision+1 WHERE s=? AND state='active' "
               "AND json_extract(rule,'$.kind')='every' AND json_extract(rule,'$.minutes')<?", (s, min_interval))


def capacity(db, s, actor):
    quota = limits(db, s)
    count, own = db.execute(
        "SELECT count(*), count(*) FILTER(WHERE owner=?) FROM open_jobs WHERE s=?", (actor, s),
    ).fetchone()
    if count >= quota["per_scope"] or own >= quota["per_member"]:
        raise Rejected("schedule_limit")


DELEGATED = ("unresolved", "track")


def permit(db, s, actor, period, kind, rule, focus, fmt="text"):
    features.require(db, s, "schedules")
    caps = capabilities(db, s, actor)
    watching = rule["kind"] in ("condition", "event")
    if watching and (kind != "group" or not {"schedule.watch", "history.read"} <= caps):
        raise Rejected("watch_forbidden")
    if watching and rule.get("images"):
        from .media import enabled
        if "media.read" not in caps or not enabled(db, s) or not features.allowed(db, s, "vision"):
            raise Rejected("watch_forbidden")
    if period:
        features.require(db, s, "group_insights")
        if fmt == "wordcloud":
            features.require(db, s, "archive")
        if focus in DELEGATED:
            if kind != "group" or not {"history.read", "schedule.agent"} <= caps:
                raise Rejected("agent_forbidden")
        elif kind != "group" or not {"history.read", "schedule.report"} <= caps:
            raise Rejected("report_forbidden")
    elif not watching and rule["kind"] != "at" and "schedule.repeat" not in caps:
        raise Rejected("repeat_forbidden")
    if rule["kind"] == "every" and rule["minutes"] < limits(db, s)["min_interval"]:
        raise Rejected("interval_too_short")


def reconcile(db, s, actor):
    """Recheck each live plan against the identical policy used at registration."""
    import json

    kind = policy(db, s)["kind"]
    rows = db.execute(
        "SELECT j.id,j.rule,j.period,j.format,m.focus FROM open_jobs j LEFT JOIN job_modes m ON m.s=j.s AND m.job=j.id "
        "WHERE j.s=? AND j.owner=? AND j.state='active'", (s, actor),
    ).fetchall()
    for row in rows:
        try:
            permit(db, s, actor, row["period"], kind, json.loads(row["rule"]), row["focus"] or "", row["format"])
        except Rejected:
            db.execute("UPDATE jobs SET state='paused',revision=revision+1 WHERE s=? AND id=?", (s, row["id"]))
