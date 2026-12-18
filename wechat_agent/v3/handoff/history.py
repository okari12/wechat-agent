"""Join on legacy identity within a verified binding. Never join on names or text."""

from dataclasses import asdict

from adapters.windows_wechat.v3.messages import numeric, source_key, timestamp

from ..contracts import Message, Rejected, digest
from ..runtime import _accept


def millis(value):
    return timestamp({"create_time": value})


def _message(t, row, normalized):
    eid = row["event_id"]
    raw = t.source.execute("SELECT * FROM inbound_events WHERE event_id=?", (eid,)).fetchone()
    if raw and raw["scope_id"] != t.old:
        raise Rejected("invalid_binding")
    ids = {r["server_msg_id"] for r in (row if normalized else None, raw) if r and r["server_msg_id"]}
    if len(ids) != 1 or not ((normalized and row["account_id"]) or (raw and raw["account_id"])):
        raise Rejected("unverified_source")
    key = source_key(ids.pop())
    kind = row["msg_type"] if normalized else "text"
    kind = {"quote": "text", "file": "card", "forward": "card"}.get(kind, kind)
    if row["is_bot"] or row["sender_id"] == t.scope.account:
        kind = "bot"
    at = (normalized and row["source_time"]) or (raw and raw["source_time"]) or row["created_at"]
    return Message(key, row["sender_id"], row["content"], millis(at), author=row["sender_name"], kind=kind)


def _history(t, table):
    normalized = table == "normalized_messages"
    for row in t.source.execute(f"SELECT * FROM {table} WHERE scope_id=? ORDER BY id", (t.old,)):
        eid = row["event_id"]
        if not normalized:
            primary = t.db.execute(
                "SELECT new_id FROM migration_sources WHERE s=? AND source_table='normalized_messages' AND source_key=?",
                (t.s, eid),
            ).fetchone()
            if primary:
                t.note(table, eid, row, primary[0], "aligned" if primary[0] else "held:unverified_source")
                continue
        try:
            message = _message(t, row, normalized)
            received = millis(row["created_at"])
        except Rejected as error:
            t.note(table, eid, row, outcome="held:" + str(error))
            continue
        # The regular receiver deduplicates aliases and aborts on conflicting stable IDs.
        _accept(t.db, t.s, message, received, backfill=True)
        t.note(table, eid, row, message.key)


def _references(t):
    for row in t.source.execute(
        "SELECT event_id,refer_svrid,refer_event_id FROM normalized_messages "
        "WHERE scope_id=? AND (refer_svrid!='' OR refer_event_id!='')",
        (t.old,),
    ):
        event = t.event(row["event_id"])
        if not event:
            continue
        target = t.event(row["refer_event_id"]) if row["refer_event_id"] else None
        server = numeric(row["refer_svrid"])
        ref = source_key(server) if server else target and target["key"]
        if (
            not ref
            or ref == event["key"]
            or (row["refer_svrid"] and not server)
            or (row["refer_event_id"] and (not target or target["key"] != ref))
            or not t.db.execute("SELECT 1 FROM events WHERE s=? AND key=?", (t.s, ref)).fetchone()
        ):
            t.note("references", row["event_id"], row, outcome="held:missing_reference")
            continue
        if event["reply_to"] and event["reply_to"] != ref:
            raise Rejected("source_conflict")
        msg = Message(
            event["key"],
            event["actor"],
            event["body"],
            event["at"],
            author=event["author"],
            kind=event["kind"],
            reply_to=ref,
        )
        t.db.execute(
            "UPDATE events SET reply_to=?,digest=? WHERE s=? AND key=?", (ref, digest(asdict(msg)), t.s, event["key"])
        )
        t.note("references", row["event_id"], row, ref)


def transfer(t):
    _history(t, "normalized_messages")
    _history(t, "group_messages")
    for row in t.records("inbound_events"):
        eid = row["event_id"]
        event = t.event(eid)
        if not event and row["account_id"] == t.scope.account and numeric(row["server_msg_id"]):
            event = t.db.execute(
                "SELECT key FROM events WHERE s=? AND key=?", (t.s, source_key(row["server_msg_id"]))
            ).fetchone()
        t.note("inbound_events", eid, row, event["key"] if event else "", "aligned" if event else "held:missing_event")
    for row in t.records("forgotten_sources"):
        eid = row["source_event_id"]
        event = t.event(eid)
        if event:
            t.db.execute("UPDATE events SET excluded=1 WHERE s=? AND key=?", (t.s, event["key"]))
        t.note(
            "forgotten_sources",
            eid,
            row,
            event["key"] if event else "",
            "excluded" if event else "held:missing_exclusion",
        )
    _references(t)
