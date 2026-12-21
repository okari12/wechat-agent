"""Backfill stable source keys, monotonic exclusions and only still-valid grants."""

from ..contracts import digest, encode
from ..persistence.storage import capabilities
from .permissions import GRANTS


def _locate(t, key):
    if not key:
        return ""
    if item := t.origins.get(key):
        return item.event_id(t.scope.peer)
    row = t.db.execute(
        "SELECT source_key FROM migration_sources WHERE s=? AND new_id=? AND source_table IN "
        "('normalized_messages','group_messages') ORDER BY source_table DESC,source_key LIMIT 1",
        (t.s, key),
    ).fetchone()
    return row[0] if row else "v3-" + digest(t.s, key)


def _grants(t):
    for grant in t.records("member_grants"):
        actor, cap = grant["user_id"], grant["capability"]
        mapping = t.mapping("member_grants", encode([actor, cap]))
        if (
            not mapping
            or mapping["outcome"] != "imported"
            or mapping["digest"] != digest(dict(grant))
            or not GRANTS[cap] <= capabilities(t.db, t.s, actor)
        ):
            continue
        t.copy("member_grants", grant)
    before = t.db.execute(
        "SELECT COUNT(*) FROM migration_sources WHERE s=? AND source_table='member_grants' AND outcome='imported'",
        (t.s,),
    ).fetchone()[0]
    after = t.out.execute("SELECT COUNT(*) FROM member_grants WHERE scope_id=?", (t.old,)).fetchone()[0]
    return before - after


def existing(t, scope):
    t.checked("scopes", t.old, scope)
    t.copy("scopes", scope, context_version=scope["context_version"] + 1, enabled=0)
    for row, _ in t.verified("known_members", "user_id"):
        t.copy("known_members", row)
    for row, _ in t.verified("group_settings", "scope_id"):
        t.copy(
            "group_settings",
            row,
            digest_time="",
            chime_enabled=0,
            auto_url_summary=0,
            free_reply=0,
            proactive_enabled=0,
        )
    for table in ("inbound_events", "normalized_messages", "group_messages"):
        for row, link in t.verified(table, "event_id"):
            updates = {}
            if table == "normalized_messages":
                ref = t.mapping("references", row["event_id"])
                updates["refer_event_id"] = _locate(t, ref["new_id"]) if ref else ""
            t.copy(table, row, **updates)
            if link["new_id"] and not t.visible(link["new_id"]):
                _forget(t, row["event_id"], t.now / 1000)
    for row in t.source.execute(
        "SELECT f.* FROM forward_media f JOIN normalized_messages n USING(event_id) WHERE n.scope_id=?", (t.old,)
    ):
        match = t.source.execute(
            "SELECT n.event_id,n.msg_type,n.media_path,f.expected,f.handles FROM normalized_messages n "
            "JOIN forward_media f USING(event_id) WHERE n.event_id=?",
            (row["event_id"],),
        ).fetchone()
        t.checked("forward_media", row["event_id"], match)
        t.copy("forward_media", row)
    # Include exclusions that arrived on either side during handoff. Propagate to all known aliases.
    for row in t.records("forgotten_sources"):
        _forget(t, row["source_event_id"], row["forgotten_at"])
        event = t.event(row["source_event_id"])
        if event:
            _forget(t, _locate(t, event["key"]), row["forgotten_at"])
    for (eid,) in t.db.execute(
        "SELECT source_key FROM migration_sources WHERE s=? AND source_table='forgotten_sources'", (t.s,)
    ):
        _forget(t, eid, t.now / 1000)
    for row, link in t.verified("group_quotes", "id"):
        if link["outcome"] == "imported":
            quote = t.db.execute(
                "SELECT source FROM quotes WHERE s=? AND number=? AND active", (t.s, row["id"])
            ).fetchone()
            if quote and t.visible(quote[0]) and not _excluded(t, _locate(t, quote[0])):
                t.copy("group_quotes", row)
    # Verify the original memory inventory, but rederive the active set below.
    for _ in t.verified("memory_items", "id"):
        pass
    return _grants(t)


def _forget(t, eid, at):
    t.out.execute(
        "INSERT INTO forgotten_sources VALUES(?,?,?) ON CONFLICT(scope_id,source_event_id) "
        "DO UPDATE SET forgotten_at=max(forgotten_at,excluded.forgotten_at)",
        (t.old, eid, at),
    )


def _excluded(t, eid):
    return t.out.execute(
        "SELECT 1 FROM forgotten_sources WHERE scope_id=? AND source_event_id=?", (t.old, eid)
    ).fetchone()


def _reference_server(t, key, eid):
    if not eid:
        return ""
    if item := t.origins.get(key):
        return item.server
    row = t.out.execute(
        "SELECT server_msg_id FROM normalized_messages WHERE scope_id=? AND event_id=?", (t.old, eid)
    ).fetchone()
    return row[0] if row else ""


def additions(t):
    count = 0
    for e in t.db.execute("SELECT * FROM events WHERE s=? ORDER BY seq", (t.s,)):
        key = e["key"]
        eid = _locate(t, key)
        present = t.out.execute(
            "SELECT 1 FROM normalized_messages WHERE scope_id=? AND event_id=?", (t.old, eid)
        ).fetchone()
        if e["excluded"]:
            _forget(t, eid, t.now / 1000)
        t.out.execute("INSERT INTO handoff_events VALUES(?,?,?,?)", (t.old, key, eid, int(not present)))
        if present:
            continue
        at, received = e["at"] / 1000, e["received"] / 1000
        ref = (
            _locate(t, e["reply_to"])
            if e["reply_to"]
            and t.db.execute("SELECT 1 FROM events WHERE s=? AND key=?", (t.s, e["reply_to"])).fetchone()
            else ""
        )
        actor, name, body, bot = e["actor"], e["author"], e["body"], e["kind"] == "bot"
        server = t.origins[key].server if key in t.origins else ""
        ref_server = _reference_server(t, e["reply_to"], ref)
        t.out.execute(
            "INSERT OR IGNORE INTO inbound_events(event_id,scope_id,received_at,account_id,source_time,"
            "ingest_mode,raw_msg_type,server_msg_id) VALUES(?,?,?,?,?,'backfill',?,?)",
            (eid, t.old, received, t.scope.account, at, e["kind"], server),
        )
        t.out.execute(
            "INSERT INTO normalized_messages(event_id,account_id,scope_id,sender_id,sender_name,is_bot,"
            "msg_type,content,refer_event_id,source_time,created_at,server_msg_id,refer_svrid) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (eid, t.scope.account, t.old, actor, name, bot, e["kind"], body, ref, at, received, server, ref_server),
        )
        if t.scope.kind == "group":
            t.out.execute(
                "INSERT OR IGNORE INTO group_messages(scope_id,event_id,sender_id,sender_name,content,"
                "is_bot,created_at) VALUES(?,?,?,?,?,?,?)",
                (t.old, eid, actor, name, body, bot, at),
            )
        count += 1
    for row in t.db.execute("SELECT m.event,m.ordinal,m.sha,m.part,m.state FROM media m WHERE s=?", (t.s,)):
        t.out.execute(
            "INSERT INTO handoff_images VALUES(?,?,?,?,?,?)",
            (t.old, _locate(t, row["event"]), row["ordinal"], row["part"], row["sha"], row["state"]),
        )
    _memory(t)
    return count


def _memory(t):
    facts = t.db.execute(
        "SELECT f.*,v.source FROM facts f JOIN fact_evidence v ON v.s=f.s AND v.fact=f.id "
        "AND v.revision=f.revision JOIN events e ON e.s=f.s AND e.key=v.source "
        "WHERE f.s=? AND f.active AND NOT f.forgotten AND NOT e.excluded "
        "ORDER BY f.id,e.seq DESC",
        (t.s,),
    )
    seen = set()
    for row in facts:
        eid = _locate(t, row["source"])
        if row["id"] in seen or _excluded(t, eid):
            continue
        seen.add(row["id"])
        shared = bool(row["shared"])
        if shared and row["subject"]:
            continue
        category = "group_culture" if shared else "member_trait" if t.scope.kind == "group" else "private"
        t.out.execute(
            "INSERT INTO memory_items(scope_id,subject_id,category,content,source_event_id,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                t.old,
                t.scope.peer if shared else row["subject"],
                category,
                row["text"],
                eid,
                row["created"] / 1000,
                row["created"] / 1000,
            ),
        )
