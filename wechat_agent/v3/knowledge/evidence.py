"""Original messages support one typed version. A withdrawal can only remove its own attestation."""

from __future__ import annotations

from ..contracts import digest

_ACTIVE = (
    " FROM verified_notes v JOIN memory_entries m ON m.s=v.s AND m.id=v.entry AND m.revision=v.revision "
    "JOIN memory_spans p ON p.s=m.s AND p.entry=m.id AND p.revision=m.revision "
    "JOIN memory_entry_sources a ON a.s=m.s AND a.entry=m.id AND a.revision=m.revision "
    "AND a.source_event_id=p.source AND a.role IN ('correction','confirmation','support') "
    "JOIN events e ON e.s=p.s AND e.key=p.source "
    "WHERE v.s=? AND m.state='active' AND (m.expires_at IS NULL OR m.expires_at>?) AND NOT e.excluded "
    "AND e.kind='text' AND e.request AND e.origin='live' "
    "AND ((m.subject_wxid=e.actor AND e.key=m.source_event_id AND a.role!='support') "
    "OR (m.subject_wxid IS NULL AND v.slot='decision')) "
)


def records(db, s, actor, now, *, shared=False, through=None):
    prefix = (
        "SELECT m.id,m.revision,m.subject_wxid,m.drawer,m.value,m.created_at,m.expires_at,e.key AS source_event_id,"
        "v.slot,v.reference AS ref,e.author,e.actor,e.at,e.seq,e.body,p.start,p.stop,p.fingerprint"
    )
    restriction = " AND m.subject_wxid IS NULL " if shared else " AND m.subject_wxid=? "
    values = (s, now) if shared else (s, now, actor)
    if through is not None:
        restriction += "AND e.seq<=? "
        values = (*values, through)
    rows = db.execute(prefix + _ACTIVE + restriction + "ORDER BY e.seq DESC,p.start DESC", values)
    result = {}
    for row in rows:
        span = row["body"][row["start"] : row["stop"]]
        if not span or row["fingerprint"] != digest(
            row["source_event_id"], span, row["slot"], row["value"], row["drawer"]
        ):
            continue
        # One row per decision for quota, correction and presentation. Keep distinct speakers.
        if row["id"] not in result:
            result[row["id"]] = dict(row)
        elif shared:
            record = result[row["id"]]
            if row["actor"] != record["actor"]:
                record.setdefault("also", {}).setdefault(row["actor"], (row["author"], row["at"]))
    return list(result.values())


def attest(db, s, entry, version, source, claim, role):
    key = source["key"]
    span = source["body"][claim.start : claim.stop]
    db.execute(
        "INSERT INTO memory_spans VALUES(?,?,?,?,?,?,?)",
        (
            s,
            entry,
            version,
            key,
            claim.start,
            claim.stop,
            digest(key, span, claim.slot, claim.value, claim.drawer),
        ),
    )
    db.execute("INSERT INTO memory_entry_sources VALUES(?,?,?,?,?)", (s, entry, version, key, role))
    if claim.slot == "decision":
        db.execute("INSERT INTO memory_episode_events VALUES(?,?,?,?,'decision')", (s, entry, version, key))
        db.execute(
            "UPDATE memory_episodes SET end_at=max(end_at,?),through_seq=max(through_seq,?) "
            "WHERE s=? AND id=? AND revision=?",
            (source["at"], source["seq"], s, entry, version),
        )


def withdraw(db, s, source):
    """The surrounding transaction has already excluded the event. Never revive a prior version."""
    affected = db.execute(
        "SELECT v.entry,m.revision,m.subject_wxid FROM verified_notes v JOIN memory_entries m "
        "ON v.entry=m.id AND m.s=v.s AND m.revision=v.revision WHERE m.s=? "
        "AND m.state='active' AND m.source_event_id=?",
        (s, source),
    ).fetchall()
    if not affected:
        return
    live = {r["id"]: r for r in records(db, s, "", 0, shared=True)}
    for entry, revision, actor in affected:
        if actor is not None or entry not in live:
            yield entry
            continue
        db.execute(
            "UPDATE memory_entries SET source_event_id=? WHERE s=? AND id=? AND revision=?",
            (live[entry]["source_event_id"], s, entry, revision),
        )
