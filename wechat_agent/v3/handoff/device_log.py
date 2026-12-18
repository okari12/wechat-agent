"""Offline binding of a drained desktop journal to selected native rows. No uploads or submissions."""

import re
from dataclasses import dataclass

from adapters.windows_wechat.v3.inbound import (
    _aliases,
    check_account,
    directory,
    sequence,
)
from adapters.windows_wechat.v3.messages import (
    decode,
    numeric,
    row_key,
    source_key,
    timestamp,
)

from .. import backup
from ..contracts import Rejected, digest


@dataclass(frozen=True, repr=False)
class Origin:
    scope: str
    key: str
    actor: str
    created: str
    server: str
    local: str
    shard: str
    slot: str
    remote: str

    def event_id(self, peer):
        # Exact identity used by the V2 receiver, including the native timestamp representation.
        return f"wechat:{peer}:{self.created}:{self.local}"


def _additional(db, scope):
    return tuple(
        key
        for (key,) in db.execute(
            "SELECT key FROM events e WHERE s=? AND NOT EXISTS (SELECT 1 FROM migration_sources m "
            "WHERE m.s=e.s AND m.new_id=e.key AND m.source_table IN ('normalized_messages','group_messages')) ORDER BY seq",
            (scope.key,),
        )
    )


def requested(frozen, scope, *, expected):
    """Select new stable keys from an independently verified review snapshot."""
    with backup.inspect(frozen, expected=expected) as db:
        if (
            not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='migration_header'").fetchone()
            or not db.execute(
                "SELECT 1 FROM migration_header WHERE s=? AND legacy=?", (scope.key, scope.kind + ":" + scope.peer)
            ).fetchone()
        ):
            raise Rejected("missing_binding")
        return _additional(db, scope)


def _drained(device):
    stamp = device.db.total_changes, device.db.execute("PRAGMA data_version").fetchone()
    if any(device.counters().values()) or device.media_pending():
        raise Rejected("device_not_drained")
    return stamp


def _source(device, row):
    aliases = list(_aliases(row))
    if not aliases:
        raise Rejected("missing_device_alias")
    found = []
    for alias in aliases:
        link = device.db.execute("SELECT source FROM wx_seen WHERE b=? AND alias=?", (device.binding, alias)).fetchone()
        if not link:
            raise Rejected("missing_device_alias")
        found.append(link[0])
    if len(set(found)) != 1:
        raise Rejected("device_alias_conflict")
    return found[0], aliases


def capture(device, chat, keys, *, limit=2048):
    """Read only the requested identities. A paused device may have outstanding acknowledgements."""
    scope = device.scope
    info = check_account(chat, scope)
    wanted = tuple(keys)
    if (
        type(limit) is not int
        or not 1 <= limit <= 8192
        or len(wanted) > limit
        or len(set(wanted)) != len(wanted)
        or device.binding != digest(scope.key, device.device)
    ):
        raise Rejected("invalid_device_request")
    stamp = _drained(device)
    mark = device.db.execute("SELECT seq FROM wx_cursor WHERE b=?", (device.binding,)).fetchone()
    if not mark:
        raise Rejected("missing_device_cursor")
    names = directory(chat, scope, info)
    rows = chat.get_messages(scope.peer, limit=limit)
    if rows is None or len(rows) > limit:
        raise Rejected("history_unavailable")
    high = max(map(sequence, rows), default=0)
    if high != mark[0] or len(rows) == limit and all(sequence(r) == high for r in rows):
        raise Rejected("history_gap")
    found = {}
    required = set(wanted)
    for row in rows:
        if sequence(row) != high and not any(
            key in required
            for key in (row_key(row), row_key(dict(row, server_id=0)) if numeric(row.get("local_id")) else "")
        ):
            continue
        key, aliases = _source(device, row)
        if key not in required:
            continue
        msg = decode(scope, row, names)
        if len(aliases) != 2 or not msg or key in found:
            raise Rejected("invalid_native_source")
        slot, remote = aliases
        found[key] = Origin(
            scope.key,
            key,
            msg.actor,
            str(row["create_time"]),
            numeric(row["server_id"]),
            numeric(row["local_id"]),
            str(row.get("shard") or ""),
            slot,
            remote,
        )
    check_account(chat, scope)
    if _drained(device) != stamp:
        raise Rejected("device_changed")
    if found.keys() != required:
        raise Rejected("missing_native_source")
    return tuple(found[key] for key in wanted)


def bind(reviews, origins):
    """Bind a complete set or fail. A review without a device remains an unbound projection."""
    if origins is None:
        return 0
    by_scope = {t.s: t for t in reviews}
    servers, ids = set(), set()
    for item in origins:
        if not isinstance(item, Origin) or item.scope not in by_scope:
            raise Rejected("invalid_native_source")
        t = by_scope[item.scope]
        if (
            not all(isinstance(v, str) for v in vars(item).values())
            or not re.fullmatch(r"[1-9][0-9]{0,9}(?:\.[0-9]{1,9})?", item.created)
            or not numeric(item.server)
            or not numeric(item.local)
            or item.remote != source_key(item.server)
            or item.slot != digest("slot", item.shard, item.local, item.created)
        ):
            raise Rejected("invalid_native_source")
        local = {"local_id": item.local, "create_time": item.created, "shard": item.shard}
        event_id = item.event_id(t.scope.peer)
        event = t.db.execute("SELECT actor,at FROM events WHERE s=? AND key=?", (t.s, item.key)).fetchone()
        if (
            not event
            or event["actor"] != item.actor
            or event["at"] != timestamp(local)
            or item.key not in (item.remote, row_key(local))
            or item.key in t.origins
            or event_id in ids
            or (t.s, item.server) in servers
            or t.source.execute(
                "SELECT 1 FROM inbound_events WHERE event_id=? OR (scope_id=? AND server_msg_id=?) "
                "UNION ALL SELECT 1 FROM normalized_messages WHERE event_id=? OR (scope_id=? AND server_msg_id=?) "
                "UNION ALL SELECT 1 FROM group_messages WHERE event_id=? LIMIT 1",
                (event_id, t.old, item.server, event_id, t.old, item.server, event_id),
            ).fetchone()
        ):
            raise Rejected("device_alias_conflict")
        ids.add(event_id)
        servers.add((t.s, item.server))
        t.origins[item.key] = item
    for t in reviews:
        required = set(_additional(t.db, t.scope))
        if required != t.origins.keys():
            raise Rejected("missing_native_source")
    return len(ids)
