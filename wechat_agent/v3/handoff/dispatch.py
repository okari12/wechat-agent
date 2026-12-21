"""Preserve old attempt evidence independently of tomorrow's occurrence."""

import re

from ..contracts import Rejected, digest, encode


def proof(row):
    """Fields that must not change when a receipt arrives after the freeze."""
    return digest(
        {key: value for key, value in dict(row).items() if key not in {"status", "updated_at", "last_error", "lease_until"}}
    )


def phase(row):
    status = row["status"]
    attempts, started = row["attempts"], row["delivery_started"]
    if status == "sent":
        return "confirmed"
    if status == "uncertain":
        return "uncertain"
    if status == "pending" and attempts == 0:
        # Legacy pending rows default delivery_started to 1 before the first claim.
        return "not_started"
    if status in ("pending", "inflight") and attempts == 1 and started == 0:
        return "not_started"
    if status in ("failed", "cancelled") and (
        not attempts or not started or row["last_error"].endswith("before_submit")
    ):
        return "closed"
    return "uncertain"


def job_id(s, rid):
    return digest("reminder", s, str(rid))[:32]


def transfer(t):
    unresolved = set()
    records = t.source.execute("SELECT * FROM outbound_commands WHERE conversation_id=?", (t.scope.peer,))
    for row in records:
        key = row["command_id"]
        match = re.fullmatch(r"remind-([1-9][0-9]{0,18})-[a-f0-9]{10}", key)
        job = job_id(t.s, match[1]) if match else ""
        outcome = phase(row)
        if job and outcome in ("uncertain", "not_started"):
            unresolved.add(job)
        t.db.execute(
            "INSERT INTO migration_dispatch VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                t.s,
                key,
                row["attempt_id"],
                job,
                outcome,
                row["attempts"],
                row["delivery_started"],
                row["created_at"],
                row["updated_at"],
                proof(row),
            ),
        )
        t.note("outbound_commands", key, row, job, outcome)
        for table in ("outbound_senders", "voice_deliveries", "sticker_deliveries"):
            detail = t.source.execute(f"SELECT * FROM {table} WHERE command_id=?", (key,)).fetchone()
            if detail:
                if table != "outbound_senders" and detail["scope_id"] != t.old:
                    raise Rejected("invalid_binding")
                t.note(table, key, detail, key, outcome)
    for row in t.records("inbox_tasks"):
        event = t.event(row["event_id"])
        status = row["status"]
        outcome = {
            "pending": "held:not_started",
            "claimed": "held:in_progress",
            "running": "held:in_progress",
            "done": "closed",
            "failed": "closed",
            "dropped": "closed",
            "cancelled": "closed",
        }.get(status, "held:unknown_task")
        t.note("inbox_tasks", row["task_id"], row, event["key"] if event else "", outcome)
    return unresolved


def archive(t):
    # Private payloads remain in the legacy archive. Keep a digest and locator, never a live registration.
    for table, fields in (
        ("turns", ("turn_id",)),
        ("derived_sources", ("asset_type", "asset_id", "source_event_id")),
        ("member_profiles", ("subject_id",)),
        ("expression_styles", ("id",)),
        ("episode_summaries", ("id",)),
        ("soup_games", ("scope_id",)),
        ("evolution_drafts", ("draft_id",)),
        ("feedback_events", ("id",)),
    ):
        for row in t.records(table):
            key = row[fields[0]] if len(fields) == 1 else encode([row[k] for k in fields])
            t.note(table, key, row, outcome="archived")
