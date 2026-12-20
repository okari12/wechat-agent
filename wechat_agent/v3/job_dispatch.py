"""Bind a scheduled occurrence to its executor in the same transaction as the clock tick.

No model, network, media or device work happens here. A fixed notice is already complete
once its outbox row exists. The other routes are picked up by the normal worker.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from . import job_tasks
from .calendar import DAY, window
from .delivery import TTL, enqueue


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
