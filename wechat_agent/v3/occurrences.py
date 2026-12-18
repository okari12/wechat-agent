"""Durable D4 registration shared by automatic and operator-initiated runs."""
from __future__ import annotations

from .calendar import DAY, window
from .contracts import Rejected, digest, identity
from .delivery import TTL, enqueue
from .storage import grant_version, trace


def deadline_for(job, anchor):
    deadline = anchor + (DAY if job.period else TTL)
    if job.period == "today":
        deadline = window("today", anchor)[0] + DAY
    elif job.period == "this_week":
        deadline = min(deadline, window("this_week", anchor)[0] + 7 * DAY)
    return deadline


def busy(db, s, job_id, now):
    return db.execute(
        "SELECT 1 FROM runs r WHERE r.s=? AND r.job=? AND ((r.state IN ('queued','running') AND r.deadline>?) "
        "OR EXISTS (SELECT 1 FROM outbox o WHERE o.s=r.s AND o.run=r.id AND "
        "(o.state='submitting' OR (o.state IN ('pending','leased') AND o.expires>?)))) LIMIT 1",
        (s, job_id, now, now),
    ).fetchone() is not None


def queue(db, scope, actor, job, now, key, occurrence, anchor, *, skip=False,
          through=None, deadline=None, overlap=True):
    s = scope["s"]
    rid = identity()
    if through is None:
        through = db.execute("SELECT coalesce(max(seq),0) FROM events WHERE s=?", (s,)).fetchone()[0]
    if deadline is None:
        deadline = deadline_for(job, anchor)
    if skip:
        state, reason = "cancelled", "skipped"
    elif deadline <= now:
        state, reason = "expired", "missed_window"
    elif overlap and busy(db, s, job.id, now):
        state, reason = "silent", "overlap"
    else:
        state, reason = ("queued" if job.period or job.rule["kind"] == "event" else "committed"), ""
    if not db.execute(
        "INSERT INTO runs(s,id,request_key,actor,job,job_rev,occurrence,anchor,through_seq,policy,"
        "memory,access,state,ready,deadline,reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(s,job,occurrence) DO NOTHING",
        (s, rid, key, actor, job.id, job.revision, occurrence, anchor, through, scope["policy"], scope["memory"],
         grant_version(db, s, actor), state, now, deadline, reason),
    ).rowcount:
        return None
    trace(db, s, rid, "schedule", reason or state, now)
    if state == "committed":
        enqueue(db, s, rid, now, f"定时提醒 · {job.text}", deadline=deadline)
    return rid


def manual(db, scope, actor, job, key, now):
    if job.next_at <= now:
        raise Rejected("job_due")
    s = scope["s"]
    if busy(db, s, job.id, now):
        raise Rejected("job_busy")
    # Calendar time and event IDs are nonnegative. Allocate in the same transaction
    # that records the request and its answer, even across concurrent consoles.
    ordinal = db.execute("SELECT min(0,coalesce(min(occurrence),0))-1 FROM runs WHERE s=? AND job=?",
                         (s, job.id)).fetchone()[0]
    run_id = queue(db, scope, actor, job, now, "manual:" + digest(actor, key), ordinal, now)
    if not run_id:
        raise Rejected("command_conflict")
    return run_id
