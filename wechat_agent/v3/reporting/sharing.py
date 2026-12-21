"""Coalesce only equivalent, public snapshots. Keep each request addressable by its own author."""

from __future__ import annotations

from dataclasses import asdict
from hashlib import sha256

from ..contracts import Rejected, digest
from ..persistence.storage import valid

NEAR_MS = 5_000


class Snapshot:
    def __init__(self):
        self.hasher = sha256()

    def stream(self, index):
        # Event sequence numbers are immutable inside a scope. Hash the selected stream before sampling.
        for row in index:
            self.hasher.update(row[0].to_bytes(8, "big"))
            yield row

    def key(self, run, args, start, end, sample, grants):
        return digest(
            run["s"],
            run["policy"],
            run["memory"],
            sorted(grants),
            args["period"],
            args.get("format", "text"),
            args.get("focus", "summary"),
            args.get("count"),
            start // 60_000,
            end // 60_000,
            self.hasher.hexdigest(),
            asdict(sample),
        )


def join(store, clock, run, key):
    """A transaction chooses the generator before any analysis, drawing or delivery."""
    from ..persistence.runtime import Deferred, check_lease, finish_run

    s, rid = run["s"], run["id"]
    wait = False
    with store.write() as db:
        now = clock()
        check_lease(db, run, now)
        leaders = db.execute(
            "SELECT r.*,o.state AS delivery FROM report_requests q JOIN runs r ON r.s=q.s AND r.id=q.run "
            "LEFT JOIN outbox o ON o.s=r.s AND o.run=r.id AND o.part=0 "
            "WHERE q.s=? AND q.fingerprint=? AND q.run=q.leader AND r.actor!=? "
            "AND q.anchor BETWEEN ? AND ? AND r.state IN ('running','queued','committed') "
            "AND r.revision=q.revision ORDER BY q.rowid LIMIT 8",
            (s, key, run["actor"], run["anchor"] - NEAR_MS, run["anchor"] + NEAR_MS),
        ).fetchall()
        leader = rid
        for other in leaders:
            if not valid(db, other):
                continue
            if other["state"] == "committed":
                if other["report_id"] != other["id"] or other["delivery"] not in (
                    "pending",
                    "leased",
                    "submitting",
                    "confirmed",
                    "uncertain",
                ):
                    continue
            else:
                wait = True
            leader = other["id"]
            break
        db.execute("DELETE FROM report_requests WHERE s=? AND run=? AND leader!=?", (s, rid, leader))
        db.execute(
            "INSERT INTO report_requests VALUES(?,?,?,?,?,?,0) ON CONFLICT(s,run) DO UPDATE SET "
            "revision=excluded.revision, fingerprint=excluded.fingerprint, anchor=excluded.anchor, "
            "leader=excluded.leader, detached=0",
            (s, rid, run["revision"], key, run["anchor"], leader),
        )
        if wait:
            finish_run(db, run, "queued", "waiting_group", now)
            db.execute(
                "UPDATE runs SET ready=? WHERE s=? AND id=?", (min(run["deadline"] - 1, now + 5000), s, rid)
            )
    if wait:
        raise Deferred()
    return leader


def check_shared(db, run, leader):
    row = db.execute(
        "SELECT r.* FROM current_report_requests q JOIN runs r ON r.s=q.s AND r.id=q.leader "
        "JOIN outbox o ON o.s=q.s AND o.run=r.id AND o.part=0 "
        "WHERE q.s=? AND q.run=? AND q.revision=? AND q.leader=? AND NOT q.detached "
        "AND r.id=r.report_id AND r.state='committed' "
        "AND o.state IN ('pending','leased','submitting','confirmed','uncertain')",
        (run["s"], run["id"], run["revision"], leader),
    ).fetchone()
    if not row or not valid(db, row):
        raise Rejected("no_report")


def delivery_owner(db, s, rid):
    link = db.execute(
        "SELECT leader,detached FROM current_report_requests WHERE s=? AND run=?", (s, rid)
    ).fetchone()
    if link and link["detached"]:
        return None
    return link["leader"] if link else rid


def detach(db, s, rid, actor):
    """Return None for non-shared requests. Already-started sends cannot be undone."""
    item = db.execute(
        "SELECT q.leader,q.detached FROM current_report_requests q JOIN runs r ON q.s=r.s AND r.id=q.run "
        "JOIN outbox o ON o.s=q.s AND o.run=q.leader AND o.part=0 WHERE q.s=? AND q.run=? AND r.actor=? "
        "AND r.state='committed' AND r.report_id=q.leader AND o.state IN ('pending','leased')",
        (s, rid, actor),
    ).fetchone()
    if not item:
        return None
    if item["detached"]:
        return False
    db.execute("UPDATE report_requests SET detached=1 WHERE s=? AND run=?", (s, rid))
    if not db.execute(
        "SELECT 1 FROM current_report_requests q WHERE q.s=? AND q.leader=? AND NOT q.detached LIMIT 1",
        (s, item["leader"]),
    ).fetchone():
        db.execute(
            "UPDATE outbox SET state='cancelled' WHERE s=? AND run=? AND state IN ('pending','leased')",
            (s, item["leader"]),
        )
    return True
