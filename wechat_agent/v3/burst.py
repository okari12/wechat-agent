"""Bounded input coalescing before the first model call. Original events stay immutable."""
from __future__ import annotations

from .contracts import Rejected
from .storage import grant_version, trace, valid

QUIET_MS = 800
HARD_MS = 3000
ADDRESS_MS = 30_000
MAX_PARTS = 6


def directed_elsewhere(message):
    return not message.addressed and (bool(message.reply_to) or message.text.lstrip().startswith(("@", "＠")))


def take_address(db, scope, message, now):
    """An empty mention is scoped to its member and cannot cross a policy or grant change."""
    if scope["kind"] != "group" or message.kind not in ("text", "voice"):
        return False
    s, actor = scope["s"], message.actor
    if message.kind == "text" and message.addressed and not message.text.strip() and not message.reply_to:
        db.execute("DELETE FROM open_mentions WHERE s=? AND expires<=?", (s, now))
        db.execute("INSERT OR REPLACE INTO open_mentions VALUES(?,?,?,?,?,?,?)",
                   (s, actor, message.key, message.at, now+ADDRESS_MS, scope["policy"], grant_version(db, s, actor)))
        return False
    if message.kind == "text" and not message.text.strip():
        return False
    pending = db.execute(
        "SELECT p.* FROM open_mentions p JOIN events e ON p.s=e.s AND p.event=e.key "
        "WHERE p.s=? AND p.actor=? AND NOT e.excluded", (s, actor),
    ).fetchone()
    if pending:
        db.execute("DELETE FROM open_mentions WHERE s=? AND actor=?", (s, actor))
        return (not directed_elsewhere(message) and pending["at"] <= message.at < pending["at"]+ADDRESS_MS
                and now < pending["expires"] and pending["policy"] == scope["policy"]
                and pending["access"] == grant_version(db, s, actor))
    return False


def short(message):
    value = message.text.strip()
    return (message.kind == "text" and 0 < len(value) <= 256 and "://" not in value
            and not value.startswith(("/", "@", "＠")))


def merge(db, scope, message, seq, now, quiet):
    if (not quiet or not short(message) or directed_elsewhere(message)
            or (scope["kind"] == "group" and message.addressed)):
        return None
    s, actor = scope["s"], message.actor
    prev = db.execute("SELECT key,actor,at,reply_to FROM events WHERE s=? AND seq<? AND origin='live' "
                      "ORDER BY seq DESC LIMIT 1", (s, seq)).fetchone()
    if not prev or prev["actor"] != actor or (message.reply_to and message.reply_to != prev["reply_to"]):
        return None
    row = db.execute(
        "SELECT r.* FROM runs r WHERE r.s=? AND r.actor=? AND r.reason='collecting' "
        "AND r.state='queued' AND r.attempts=0 AND r.ready>? AND r.revision=1 "
        "AND NOT EXISTS (SELECT 1 FROM run_links l WHERE l.s=r.s AND l.child=r.id AND l.kind='candidate') "
        "AND (r.event=? OR r.id IN (SELECT run FROM fragments WHERE s=? AND event=?))",
        (s, actor, now, prev["key"], s, prev["key"]),
    ).fetchone()
    if not row or not valid(db, row):
        return None
    first = db.execute("SELECT at FROM events WHERE s=? AND key=?", (s, row["event"])).fetchone()
    if not prev["at"] <= message.at <= first["at"]+HARD_MS:
        return None
    count = db.execute("SELECT count(*) FROM fragments WHERE s=? AND run=?", (s, row["id"])).fetchone()[0]
    if count >= MAX_PARTS-1:
        return None
    db.execute("INSERT INTO fragments VALUES(?,?,?,?)", (s, row["id"], message.key, count+1))
    db.execute("UPDATE events SET request=1 WHERE s=? AND key=?", (s, message.key))
    until = min(row["anchor"] + HARD_MS, now + quiet)
    db.execute("UPDATE runs SET ready=? WHERE s=? AND id=?", (until, s, row["id"]))
    trace(db, s, row["id"], "input", "joined", now)
    return row["id"]


def attach(db, s, rid, first):
    extra = db.execute(
        "SELECT e.key,e.body,e.excluded,e.seq FROM fragments f JOIN events e ON e.s=f.s AND e.key=f.event "
        "WHERE f.s=? AND f.run=? ORDER BY f.position", (s, rid),
    ).fetchall()
    if not extra:
        return dict(first)
    if any(e["excluded"] for e in extra):
        raise Rejected("access_changed")
    parts = [(e["key"], e["body"]) for e in (first, *extra)]
    return dict(first, body="\n".join(body for _, body in parts), seq=extra[-1]["seq"], parts=parts)


def evidence(event, value):
    for key, raw in event.get("parts", [(event["key"], event["body"])]):
        if value in raw:
            return key
    raise Rejected("invalid_arguments")
