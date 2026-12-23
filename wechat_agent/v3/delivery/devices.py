"""Transport presence and revocable instance leases. All times are server times."""
from __future__ import annotations

import re

from ..activity.trace_detail import foreground_label, packed
from ..contracts import Rejected, identifier, identity
from ..persistence.storage import policy, trace, valid

FRESH_MS = 30_000
READ_STATES = ("ok", "wrong_account", "group_unavailable", "history_unavailable", "history_gap",
               "history_regressed", "cursor_changed", "storage_failure", "stopped")
DESKTOP_STATES = ("ready", "receive_only", "reading_media", "unfocused", "wrong_account", "wrong_window",
                  "wrong_target", "ambiguous_title", "window_unavailable", "input_unavailable",
                  "draft", "desktop_unavailable", "switch_failed", "stopped")
COUNTERS = ("pending", "blocked", "receipts", "rejected")


def _row(db, s, device):
    return db.execute("SELECT * FROM adapter_sessions WHERE s=? AND device=?", (s, device)).fetchone()


def _fresh(row, now):
    return row is not None and row["read"] != "stopped" and 0 <= now - row["seen"] < FRESH_MS


def _exports(db, s, now):
    """A selection made after ingress can be picked up by an existing heartbeat."""
    rows = db.execute(
        "SELECT r.*,x.event AS source,e.kind AS media_kind FROM runs r JOIN media_refs x "
        "ON x.s=r.s AND x.run=r.id JOIN events e ON e.s=x.s AND e.key=x.event "
        "LEFT JOIN clip_inputs c ON c.s=r.s AND c.run=r.id AND c.event=x.event "
        "LEFT JOIN media m ON m.s=r.s AND m.event=x.event AND m.ordinal=1 AND m.ticket=x.ticket "
        "WHERE r.s=? AND r.state='queued' AND r.reason='waiting_media' AND NOT e.excluded "
        "AND r.revision=1 AND r.deadline>? AND ((c.state='pending' AND c.expires>?) OR "
        "(m.state='pending' AND m.expires>?)) LIMIT 8", (s, now, now, now))
    return [{"source": r["source"], "question": r["event"], "kind": r["media_kind"]}
            for r in rows if valid(db, r, now=now)]


def heartbeat(app, scope, device, data, *, guard=None):
    detail = data.get("detail", "")
    if (set(data) - {"detail"} != {"protocol", "instance", "read", "desktop", *COUNTERS}
            or not isinstance(detail, str) or len(detail) > 96
            or type(data["protocol"]) is not int or data["protocol"] != 3
            or not isinstance(data["instance"], str) or not re.fullmatch("[a-f0-9]{32}", data["instance"])
            or data["read"] not in READ_STATES or data["desktop"] not in DESKTOP_STATES
            or any(type(data[k]) is not int or not 0 <= data[k] < 2**31 for k in COUNTERS)):
        raise Rejected("invalid_heartbeat")
    if detail and data["desktop"] not in ("ready", "receive_only", "reading_media", "stopped"):
        detail = "fg=" + foreground_label(detail.removeprefix("fg="))
    else:
        detail = ""
    with app.store.write() as db:
        s, now = scope.key, app.clock()
        policy(db, s)
        if guard:
            guard(db, now)
        previous = _row(db, s, device)
        if _fresh(previous, now) and previous["instance"] != data["instance"]:
            raise Rejected("device_busy")
        lease = previous["lease"] if _fresh(previous, now) else identity()
        db.execute("INSERT OR REPLACE INTO adapter_sessions(s,device,instance,lease,seen,read,desktop,"
                   "pending,blocked,receipts,rejected,detail) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                   (s, device, data["instance"], lease, now, data["read"], data["desktop"],
                    *(data[k] for k in COUNTERS), detail))
        if detail:
            # A repeated heartbeat should not add a trace every ten seconds for the same stalled task.
            for (rid,) in db.execute(
                "SELECT DISTINCT run FROM outbox o WHERE s=? AND state='pending' AND ready<=? AND expires>? "
                "AND NOT EXISTS (SELECT 1 FROM trace t WHERE t.s=o.s AND t.run=o.run "
                "AND t.stage='desktop' AND t.code=? AND t.detail=?)",
                (s, now, now, data["desktop"], packed(detail)),
            ):
                trace(db, s, rid, "desktop", data["desktop"], now, detail=detail)
        pending = data["desktop"] == "reading_media" and db.execute(
            "SELECT 1 FROM outbox WHERE s=? AND state='pending' AND ready<=? AND expires>? LIMIT 1",
            (s, now, now),
        ).fetchone() is not None
        result = {"lease": lease, "valid_ms": FRESH_MS, "yield_preview": pending}
        if data["read"] == "ok" and getattr(app, "fast_provider", None) and (exports := _exports(db, s, now)):
            result["media_refs"] = exports
        return result


def require(db, s, device, lease, now):
    row = _row(db, s, device)
    if not _fresh(row, now) or row["lease"] != lease:
        raise Rejected("stale_device")
    if row["read"] != "ok":
        raise Rejected("intake_paused")
    return row["desktop"] == "ready"


def status(app, scope, device):
    with app.store.read() as db:
        policy(db, scope.key)
        row = _row(db, scope.key, identifier(device))
        if not row:
            return {"fresh": False, "receiving": False, "ready": False, "seen": None}
        fresh = _fresh(row, app.clock())
        listening = fresh and row["read"] == "ok"
        return {"fresh": fresh, "receiving": listening, "ready": listening and row["desktop"] == "ready",
                **({"detail": row["detail"]} if row["detail"] else {}),
                **{key: row[key] for key in ("seen", "read", "desktop", *COUNTERS)}}


def keep_sender(db, scope, device, lease, item, now, until):
    """Renew only a live owner. Never revive a stale process or expand an item's expiry."""
    if until <= now or not db.execute(
        "UPDATE senders SET until_ms=? WHERE account=? AND device=? AND until_ms>?",
        (until, scope.account, device, now),
    ).rowcount:
        return False
    db.execute("UPDATE outbox SET until_ms=? WHERE s=? AND id=?", (until, scope.key, item))
    db.execute("UPDATE adapter_sessions SET seen=? WHERE s=? AND device=? AND lease=?", (now, scope.key, device, lease))
    db.execute(
        "UPDATE directory_host SET seen=? WHERE account=? AND device=? "
        "AND seen IS NOT NULL AND ? - seen >= 0 AND ? - seen < ? "
        "AND instance=(SELECT instance FROM adapter_sessions WHERE s=? AND device=? AND lease=?)",
        (now, scope.account, device, now, now, FRESH_MS, scope.key, device, lease),
    )
    return True
