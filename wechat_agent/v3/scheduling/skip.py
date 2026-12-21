"""Skip one clock occurrence without revoking a different occurrence or a manual delivery."""

from __future__ import annotations

from ..contracts import Rejected
from ..persistence.storage import trace


def changed_since_input(db, run, job):
    """Do not retarget an unqualified skip if the current tick was resolved while waiting."""
    return (
        db.execute(
            "SELECT 1 FROM trace arrival JOIN runs r ON r.s=arrival.s AND r.job=? AND r.job_rev=? "
            "JOIN trace change ON change.s=r.s AND change.run=r.id AND change.stage='delivery' "
            "WHERE arrival.s=? AND arrival.run=? AND arrival.stage='input' AND change.seq>arrival.seq "
            "AND r.request_key LIKE 'timer:%' AND r.deadline>? LIMIT 1",
            (job.id, job.revision, run["s"], run["id"], run["anchor"]),
        ).fetchone()
        is not None
    )


def pending(db, s, job, now):
    """Return only unsubmitted automatic ticks of the live generation."""
    return db.execute(
        "SELECT r.id,r.occurrence FROM runs r WHERE r.s=? AND r.job=? AND r.job_rev=? "
        "AND r.occurrence>0 AND r.request_key LIKE 'timer:%' AND r.deadline>? "
        "AND (r.state IN ('queued','running') OR (r.state='committed' AND EXISTS "
        "(SELECT 1 FROM outbox o WHERE o.s=r.s AND o.run=r.id AND o.state IN ('pending','leased') AND o.expires>?))) "
        "AND NOT EXISTS (SELECT 1 FROM outbox o WHERE o.s=r.s AND o.run=r.id "
        "AND o.state IN ('submitting','uncertain','confirmed')) ORDER BY r.occurrence DESC LIMIT 2",
        (s, job.id, job.revision, now, now),
    ).fetchall()


def target(db, s, job, args, now):
    """Omitting the date is ambiguous when both a pending and a future reminder exist."""
    explicit = args.get("occurrence")
    if "occurrence" in args and (type(explicit) is not int or explicit <= 0):
        raise Rejected("invalid_arguments")
    if explicit == job.next_at:
        return explicit
    rows = pending(db, s, job, now)
    if explicit is None:
        if rows:
            raise Rejected("ambiguous_occurrence")
        return job.next_at
    if len(rows) != 1 or rows[0]["occurrence"] != explicit:
        raise Rejected("stale_job")
    return explicit


def apply(db, s, actor, old, updated, occurrence, now):
    # As for register_due, advancing the calendar changes Job.ref without changing the delivery
    # generation. In particular, already registered January messages survive a skip of February.
    if occurrence == old.next_at:
        if (
            db.execute(
                "UPDATE jobs SET next_at=? WHERE s=? AND id=? AND owner=? AND revision=? AND next_at=?",
                (updated.next_at, s, old.id, actor, old.revision, old.next_at),
            ).rowcount
            != 1
        ):
            raise Rejected("stale_job")
    else:
        rows = pending(db, s, old, now)
        if len(rows) != 1 or rows[0]["occurrence"] != occurrence:
            raise Rejected("stale_job")
        rid = rows[0]["id"]
        db.execute(
            "UPDATE runs SET state='cancelled',reason='skipped',lease=NULL,until_ms=NULL WHERE s=? AND id=?",
            (s, rid),
        )
        db.execute(
            "UPDATE outbox SET state='cancelled' WHERE s=? AND run=? AND state IN ('pending','leased')",
            (s, rid),
        )
        trace(db, s, rid, "schedule", "skipped", now)
    db.execute("INSERT INTO exceptions VALUES(?,?,?,?)", (s, old.id, occurrence, old.revision))
