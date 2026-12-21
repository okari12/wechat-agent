"""Bind a scheduled occurrence to its executor in the same transaction as the clock tick.

No model, network, media or device work happens here. A fixed notice is already complete
once its outbox row exists. The other routes are picked up by the normal worker.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass

from ..contracts import Rejected
from ..delivery.outbox import TTL, enqueue
from ..persistence.storage import policy
from . import job_tasks
from . import policy as schedule_policy
from .calendar import DAY, window


def _notice(db, s, rid, job, now, deadline):
    enqueue(db, s, rid, now, f"定时提醒 · {job.text}", deadline=deadline)


def _agent(db, s, rid, job, now, deadline):
    task = job_tasks.stored(db, s, job.id)
    db.execute("INSERT INTO read_runs(s,run,connection) VALUES(?,?,?)", (s, rid, task["connection"]))


@dataclass(frozen=True)
class Handoff:
    deadline: int
    state: str = "queued"
    register: Callable | None = None


def for_job(job, anchor):
    if job.format == "agent":
        return Handoff(anchor + TTL, register=_agent)
    if job.period:
        deadline = window("today", anchor)[0] + DAY if job.period == "today" else anchor + DAY
        if job.period == "this_week":
            deadline = min(deadline, window("this_week", anchor)[0] + 7 * DAY)
        return Handoff(deadline)
    if job.rule["kind"] == "event":
        return Handoff(anchor + TTL)
    return Handoff(anchor + TTL, "committed", _notice)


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
