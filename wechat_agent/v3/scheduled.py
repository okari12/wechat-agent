"""Resolve a trusted stored plan. Never run a free-form planner for a timer."""
from __future__ import annotations

import json

from . import schedule_policy
from .contracts import Rejected
from .storage import policy


def request(db, run):
    s = run["s"]
    row = db.execute(
        "SELECT j.*,m.focus FROM jobs j LEFT JOIN job_modes m ON m.s=j.s AND m.job=j.id "
        "WHERE j.s=? AND j.id=? AND j.owner=? AND j.revision=? AND j.state='active'",
        (s, run["job"], run["actor"], run["job_rev"]),
    ).fetchone()
    if not row:
        raise Rejected("stale_job")
    focus = row["focus"]
    rule = json.loads(row["rule"])
    schedule_policy.permit(db, s, run["actor"], row["period"], policy(db, s)["kind"], rule, focus, row["format"])
    if row["format"] == "wordcloud":
        return {"action": "wordcloud", "period": row["period"]}
    if rule["kind"] == "event":
        return {"action": "watch_event", "topic": rule["topic"], "images": rule["images"]}
    if focus in schedule_policy.DELEGATED:
        return {"action": "follow_up", "period": row["period"], "focus": focus}
    args = {"action": "report", "period": row["period"], "format": row["format"]}
    if focus:
        args["focus"] = focus
    return args
