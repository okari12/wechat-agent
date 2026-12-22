"""Select prior requests by original admission order, never by arrival of a late receipt."""

from __future__ import annotations

from ..persistence.storage import capabilities, valid
from ..scheduling import alerts
from ..scheduling.calendar import DAY

PROMPT_MS = 300_000
ISSUE_MS = 900_000
FOLLOW_MS = 90_000
HISTORY_MS = 7 * DAY
MAX_HISTORY = 6

# A diagnostic is a view, not a new business request. Passive ASR and skipped interjections are not turns.
_INPUTS = "(r.request_key LIKE 'event:%' OR r.request_key LIKE 'follow:%' OR r.request_key LIKE 'voice:%' OR r.request_key LIKE 'auto-share:%')"
_AUTOMATIC = "(r.job IS NOT NULL OR r.request_key LIKE 'join:%')"

# A status listing is a snapshot. Never feed that text back after newer receipts arrive.
EXCLUDE_VIEWS = "AND NOT EXISTS(SELECT 1 FROM trace t WHERE t.s=r.s AND t.run=r.id AND t.stage='view' AND t.code='activity') "


def visible(db, row, now):
    """Delivery can outlive access to the original context. Apply the stricter read boundary here."""
    if not valid(db, row, now=now) and not (
        row["job"] and row["state"] in ("failed", "expired") and alerts.authorized(db, row)
    ):
        return False
    return bool(
        db.execute(
            "SELECT 1 FROM scopes s LEFT JOIN members m ON m.s=s.s AND m.actor=? "
            "LEFT JOIN conversation_resets c ON c.s=s.s AND c.actor=? "
            "WHERE s.s=? AND s.enabled AND s.policy=? AND s.memory=? AND coalesce(m.revision,0)=? "
            "AND (c.through_seq IS NULL OR c.through_seq<=?) "
            "AND NOT EXISTS(SELECT 1 FROM assistant_parts p WHERE p.s=s.s AND p.run=? AND p.withdrawn) "
            "AND NOT EXISTS(SELECT 1 FROM events e WHERE e.s=s.s AND e.key=? AND e.excluded) "
            "AND NOT EXISTS(SELECT 1 FROM amendments a JOIN events e ON e.s=a.s AND e.key=a.event "
            "WHERE a.s=s.s AND a.run=? AND e.excluded) "
            "AND NOT EXISTS(SELECT 1 FROM bound_inputs b JOIN events e ON e.s=b.s AND e.key=b.source "
            "WHERE b.s=s.s AND b.run=? AND e.excluded) "
            "AND NOT EXISTS(SELECT 1 FROM fragments f JOIN events e ON e.s=f.s AND e.key=f.event "
            "WHERE f.s=s.s AND f.run=? AND e.excluded)",
            (
                row["actor"],
                row["actor"],
                row["s"],
                row["policy"],
                row["memory"],
                row["access"],
                row["through_seq"],
                row["id"],
                row["event"],
                row["id"],
                row["id"],
                row["id"],
            ),
        ).fetchone()
    )


def uninterrupted(db, row, through, now, *, window=FOLLOW_MS):
    """Measure from the last real receipt, including a late confirmation after submission."""
    result = db.execute(
        "SELECT c.received,coalesce(p.through_seq,r.through_seq) AS at_seq, s.account "
        "FROM runs r JOIN scopes s ON s.s=r.s JOIN outbox o ON o.s=r.s AND o.run=r.id "
        "JOIN receipts c ON c.s=o.s AND c.attempt=o.current AND c.result='confirmed' "
        "LEFT JOIN assistant_parts p ON p.s=o.s AND p.item=o.id "
        "WHERE r.s=? AND r.id=? AND o.state='confirmed' AND NOT coalesce(p.withdrawn,0) "
        "ORDER BY c.received DESC,o.part DESC LIMIT 1",
        (row["s"], row["id"]),
    ).fetchone()
    if not result or not 0 <= now - result["received"] <= window:
        return False
    return not db.execute(
        "SELECT 1 FROM events WHERE s=? AND seq>? AND seq<=? AND received>=? AND origin='live' "
        "AND actor NOT IN (?,?) AND kind NOT IN ('system','bot') LIMIT 1",
        (row["s"], result["at_seq"], through, result["received"], row["actor"], result["account"]),
    ).fetchone()


def public_visible(db, row, actor):
    """A confirmed packet cannot cross the viewing member's own reset boundary."""
    return (
        "history.read" in capabilities(db, row["s"], actor)
        and not db.execute(
            "SELECT 1 FROM conversation_resets WHERE s=? AND actor=? AND through_seq>?",
            (row["s"], actor, row["through_seq"]),
        ).fetchone()
    )


def target(db, s, actor, through, now, *, quote="", automatic=False, before=None, include_views=False):
    """A quote must match exactly. A non-owner may only inspect a confirmed public output."""
    if quote:
        select = (
            "r.id IN (SELECT id FROM runs WHERE s=? AND event=? UNION ALL "
            "SELECT run FROM outbox WHERE s=? AND id=? AND state='confirmed')"
        )
        params = (s, quote, s, quote)
    else:
        select, params = "r.actor=?", (actor,)
    if before:
        select += " AND r.rowid<(SELECT rowid FROM runs WHERE s=? AND id=?)"
        params += (s, before)
    eligible = f"({_INPUTS} OR {_AUTOMATIC})" if automatic or quote else _INPUTS
    exclude = "" if include_views else EXCLUDE_VIEWS
    row = db.execute(
        "SELECT r.* FROM runs r LEFT JOIN events e ON e.s=r.s AND e.key=r.event "
        "WHERE r.s=? AND r.through_seq<=? AND (r.job IS NOT NULL OR e.seq<=?) "
        f"AND {eligible} AND r.state!='silent' AND {select} {exclude} ORDER BY r.rowid DESC LIMIT 1",
        (s, through, through, *params),
    ).fetchone()
    if not row or not visible(db, row, now):
        return None
    if row["actor"] != actor and (row["event"] == quote or not public_visible(db, row, actor)):
        return None
    return row


def history(db, run, now):
    """Own visible actions only. Never fetch another user's arguments or bind an unrelated quote."""
    cutoff = now - HISTORY_MS
    rows = db.execute(
        "SELECT r.* FROM runs current JOIN runs r ON r.s=current.s AND r.actor=current.actor "
        "LEFT JOIN events e ON e.s=r.s AND e.key=r.event "
        "WHERE current.s=? AND current.id=? AND current.actor=? AND r.rowid<current.rowid "
        "AND r.anchor BETWEEN ? AND ? AND r.through_seq<=? AND (r.job IS NOT NULL OR e.seq<=?) "
        f"AND ({_INPUTS} OR {_AUTOMATIC}) AND r.state!='silent' "
        f"{EXCLUDE_VIEWS} ORDER BY r.rowid DESC LIMIT ?",
        (
            run["s"],
            run["id"],
            run["actor"],
            cutoff,
            run["anchor"],
            run["through_seq"],
            run["through_seq"],
            3 * MAX_HISTORY,
        ),
    )
    found = 0
    for row in rows:
        if visible(db, row, now):
            yield row
            found += 1
            if found >= MAX_HISTORY:
                return
