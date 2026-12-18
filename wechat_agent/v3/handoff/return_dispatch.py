"""Merge delivery proof monotonically. None of these rows is eligible for a worker."""

import json

from ..contracts import Rejected, digest
from . import dispatch


def _legacy(t):
    count = 0
    for row in t.source.execute("SELECT * FROM outbound_commands WHERE conversation_id=?", (t.scope.peer,)):
        count += 1
        key = row["command_id"]
        saved = t.db.execute("SELECT * FROM migration_dispatch WHERE s=? AND command=?", (t.s, key)).fetchone()
        if not saved or saved["proof"] != dispatch.proof(row) or row["updated_at"] < saved["updated"]:
            raise Rejected("legacy_diverged")
        phase = saved["phase"]
        if t.mapping("outbound_commands", key)["digest"] != digest(dict(row)):
            # A late positive receipt can only strengthen an unresolved, already begun attempt.
            if (
                phase != "uncertain"
                or not saved["attempt"]
                or not saved["started"]
                or row["status"] not in ("sent", "uncertain")
            ):
                raise Rejected("legacy_diverged")
            phase = dispatch.phase(row)
        status = {"confirmed": "sent", "uncertain": "uncertain", "closed": "cancelled", "not_started": "held"}[phase]
        t.copy("outbound_commands", row, status=status, lease_until=0)
        t.out.execute(
            "INSERT INTO handoff_deliveries VALUES(?,?,?,?,?,?,?,?,?)",
            (t.old, "v2", key, saved["attempt"], saved["job"], None, phase, row["kind"], ""),
        )
        for table in ("outbound_senders", "voice_deliveries", "sticker_deliveries"):
            detail = t.source.execute(f"SELECT * FROM {table} WHERE command_id=?", (key,)).fetchone()
            if detail:
                t.checked(table, key, detail)
                t.copy(table, detail)
    if count != t.db.execute("SELECT count(*) FROM migration_dispatch WHERE s=?", (t.s,)).fetchone()[0]:
        raise Rejected("legacy_diverged")
    for task, link in t.verified("inbox_tasks", "task_id"):
        state = task["status"] if link["outcome"] == "closed" else "held"
        t.copy("inbox_tasks", task, status=state, job_owner="", job_until=0)


def _v3(t):
    t.out.executemany(
        "INSERT INTO handoff_attempts VALUES(?,?,?,?,?,?,?)",
        t.db.execute("SELECT ?,item,id,number,claimed,begun,result FROM attempts WHERE s=?", (t.old, t.s)),
    )
    for row in t.db.execute(
        "SELECT o.*,r.job,r.occurrence,a.begun,p.received FROM outbox o JOIN runs r ON o.s=r.s AND o.run=r.id "
        "LEFT JOIN attempts a ON a.s=o.s AND a.id=o.current AND a.item=o.id "
        "LEFT JOIN receipts p ON p.s=a.s AND p.attempt=a.id AND p.result='confirmed' WHERE o.s=?",
        (t.s,),
    ):
        if row["state"] == "confirmed" and (row["begun"] is None or row["received"] is None):
            raise Rejected("missing_receipt")
        phase = {
            "pending": "not_started",
            "leased": "not_started",
            "submitting": "uncertain",
            "uncertain": "uncertain",
            "confirmed": "confirmed",
        }.get(row["state"], "closed")
        if phase != "confirmed" and row["begun"] is not None:
            phase = "uncertain"
        t.out.execute(
            "INSERT INTO handoff_deliveries VALUES(?,?,?,?,?,?,?,?,?)",
            (
                t.old,
                "v3",
                row["id"],
                row["current"] or "",
                row["job"] or "",
                row["occurrence"],
                phase,
                row["kind"],
                row["asset"],
            ),
        )
    for receipt in t.db.execute(
        "SELECT r.*,a.item FROM receipts r JOIN attempts a ON r.s=a.s AND r.attempt=a.id WHERE r.s=?", (t.s,)
    ):
        t.out.execute(
            "INSERT INTO handoff_receipts VALUES(?,?,?,?,?)",
            (t.old, receipt["item"], receipt["attempt"], receipt["result"], receipt["received"]),
        )
    # Include registered work that had not produced an outbound item at freeze time.
    for run in t.db.execute("SELECT * FROM runs WHERE s=? AND state IN ('queued','running')", (t.s,)):
        t.out.execute(
            "INSERT INTO handoff_work VALUES(?,?,?,?,?)",
            (t.old, run["id"], run["job"], run["occurrence"], run["state"]),
        )


def _spec(row):
    rule = json.loads(row["rule"])
    if row["period"] or rule["kind"] not in ("at", "daily", "weekly", "monthly"):
        return None
    if rule["kind"] == "monthly":
        return f"monthly:{rule['day']}"
    return "" if rule["kind"] == "at" else rule["kind"]


def jobs(t):
    for job in t.db.execute("SELECT * FROM jobs WHERE s=?", (t.s,)):
        link = t.db.execute(
            "SELECT source_key,outcome FROM migration_sources WHERE s=? AND source_table='reminders' AND new_id=?",
            (t.s, job["id"]),
        ).fetchone()
        spec = _spec(job)
        rid = int(link["source_key"]) if link else None
        if spec is None:
            reason = "unsupported"
        elif (link and link["outcome"] == "fired") or job["next_at"] == 0:
            reason = "fired"
        elif job["state"] == "cancelled":
            reason = "cancelled"
        elif job["state"] == "paused":
            reason = "paused"
        else:
            reason = "review"
        # Even representable future reminders stay paused in the review copy.
        status = reason if reason in ("cancelled", "fired") else "paused"
        if rid is None and spec is not None:
            at = job["next_at"] or json.loads(job["rule"])["at_ms"]
            rid = t.out.execute(
                "INSERT INTO reminders(scope_id,conversation_id,creator_id,content,trigger_at,repeat_spec,status,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (t.old, t.scope.peer, job["owner"], job["text"], at / 1000, spec, status, t.now / 1000, t.now / 1000),
            ).lastrowid
            t.out.execute("INSERT INTO reminder_requests VALUES(?,?)", ("v3:" + digest(t.s, job["id"]), rid))
        elif rid and spec is not None:
            t.out.execute(
                "UPDATE reminders SET status=?,content=?,repeat_spec=?,trigger_at=CASE WHEN ?>0 THEN ? "
                "ELSE trigger_at END WHERE scope_id=? AND id=?",
                (status, job["text"], spec, job["next_at"], job["next_at"] / 1000, t.old, rid),
            )
        t.out.execute(
            "INSERT INTO handoff_jobs VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                t.old,
                job["id"],
                rid,
                job["revision"],
                job["next_at"],
                job["owner"],
                job["text"],
                job["rule"],
                job["state"],
                reason,
            ),
        )


def transfer(t):
    _legacy(t)
    _v3(t)
    for row, link in t.verified("reminders", "id"):
        status = row["status"] if row["status"] in ("cancelled", "fired") else "paused"
        t.copy("reminders", row, status=status)
        if (
            link["new_id"]
            and not t.db.execute("SELECT 1 FROM jobs WHERE s=? AND id=?", (t.s, link["new_id"])).fetchone()
        ):
            raise Rejected("missing_job")
    requests = t.source.execute(
        "SELECT q.* FROM reminder_requests q JOIN reminders r ON r.id=q.reminder_id WHERE r.scope_id=?", (t.old,)
    )
    for row in requests:
        t.checked("reminder_requests", row["request_key"], row)
        t.copy("reminder_requests", row)
    if (
        t.out.execute(
            "SELECT count(*) FROM reminder_requests q JOIN reminders r ON r.id=q.reminder_id WHERE r.scope_id=?",
            (t.old,),
        ).fetchone()[0]
        != t.db.execute(
            "SELECT count(*) FROM migration_sources WHERE s=? AND source_table='reminder_requests'", (t.s,)
        ).fetchone()[0]
    ):
        raise Rejected("legacy_diverged")
