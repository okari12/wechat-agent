"""Explicit account directory. No message, member list or grant crosses this port."""

from __future__ import annotations

import re

from ..contracts import Rejected, Scope, digest, identifier, identity
from .devices import FRESH_MS


def bind(store, account, device):
    """Directory and single-peer stores have distinct trust boundaries, even while empty."""
    identifier(account)
    identifier(device)
    with store.write() as db:
        row = db.execute("SELECT account,device FROM directory_host").fetchone()
        if row and tuple(row) == (account, device):
            return
        if row or db.execute("SELECT 1 FROM scopes LIMIT 1").fetchone():
            raise Rejected("scope_or_owner_mismatch")
        db.execute("INSERT INTO directory_host(id,account,device) VALUES(1,?,?)", (account, device))


def _fresh(host, now):
    return host is not None and host["seen"] is not None and 0 <= now - host["seen"] < FRESH_MS


def snapshot(groups):
    if not isinstance(groups, list) or len(groups) > 1024:
        raise Rejected("invalid_directory")
    names = {}
    for row in groups:
        if not isinstance(row, dict) or set(row) != {"peer", "name"}:
            raise Rejected("invalid_directory")
        peer, name = identifier(row["peer"]), row["name"]
        if (
            not re.fullmatch(r"[A-Za-z0-9._-]{1,128}@chatroom", peer)
            or peer in names
            or not isinstance(name, str)
            or len(name) > 128
            or not name.isprintable()
            or name != name.strip()
        ):
            raise Rejected("invalid_directory")
        names[peer] = name
    return names


def _replace(db, account, device, names):
    known = {
        r["peer"]: r
        for r in db.execute(
            "SELECT d.*,c.peer FROM directory_rooms d JOIN scopes c ON c.s=d.s WHERE account=?", (account,)
        )
    }
    for peer, name in names.items():
        prior = known.pop(peer, None)
        if prior:
            if prior["name"] != name or not prior["present"]:
                db.execute("UPDATE directory_rooms SET name=?,present=1 WHERE s=?", (name, prior["s"]))
            continue
        s = Scope(account, "group", peer).key
        db.execute("INSERT INTO scopes(s,account,kind,peer,enabled) VALUES(?,?,'group',?,0)", (s, account, peer))
        db.execute("INSERT INTO directory_rooms VALUES(?,?,?,1,?)", (s, digest(s, device), name, identity()))
    for room in known.values():
        if room["present"]:
            db.execute("UPDATE directory_rooms SET present=0,generation=? WHERE s=?", (identity(), room["s"]))
            db.execute("DELETE FROM adapter_sessions WHERE s=?", (room["s"],))


def sync(app, account, device, data):
    """An authenticated adapter supplies a complete snapshot, or polls for operator changes."""
    if (
        not isinstance(data, dict)
        or set(data) - {"groups", "outbox"} != {"protocol", "instance"}
        or data.get("outbox", True) is not True
        or type(data["protocol"]) is not int
        or data["protocol"] != 3
        or not isinstance(data["instance"], str)
        or not re.fullmatch("[0-9a-f]{32}", data["instance"])
    ):
        raise Rejected("invalid_directory")
    instance = data["instance"]
    names = snapshot(data["groups"]) if "groups" in data else None
    checksum = digest(names) if names is not None else None
    with app.store.write() if names is not None else app.store.read() as db:
        now = app.clock()
        host = db.execute("SELECT * FROM directory_host WHERE account=? AND device=?", (account, device)).fetchone()
        if not host:
            raise Rejected("wrong_binding")
        if _fresh(host, now) and host["instance"] != instance:
            raise Rejected("device_busy")
        if names is not None:
            if host["instance"] != instance:
                # Individual rooms may have refreshed their heartbeat after the last directory snapshot.
                db.execute(
                    "DELETE FROM adapter_sessions WHERE device=? AND s IN (SELECT s FROM directory_rooms)", (device,)
                )
            if host["checksum"] != checksum:
                _replace(db, account, device, names)
            db.execute("UPDATE directory_host SET instance=?,seen=?,checksum=?", (instance, now, checksum))
        elif not _fresh(host, now):
            raise Rejected("directory_stale")
        items = []
        for row in db.execute(
            "SELECT c.s,c.peer,d.generation FROM directory_rooms d JOIN scopes c ON c.s=d.s "
            "WHERE account=? AND d.present AND c.enabled ORDER BY c.s",
            (account,),
        ):
            item = {"peer": row["peer"], "generation": row["generation"]}
            if "outbox" in data:
                item["pending"] = app.delivery.pending(db, row["s"], now)
            items.append(item)
        return {"enabled": items}


def describe(db, s, now):
    row = db.execute(
        "SELECT d.name,d.present,h.seen FROM directory_rooms d CROSS JOIN directory_host h WHERE d.s=?", (s,)
    ).fetchone()
    return fields(row, now)


def fields(row, now):
    if not row or row["present"] is None:
        return {}
    return {"name": row["name"], "available": bool(row["present"] and _fresh(row, now))}


def resolve(db, account, device, binding, generation, now, *, receipt=False, instance=None):
    row = db.execute(
        "SELECT c.peer,c.enabled,d.present,d.generation,h.seen,h.instance FROM directory_host h "
        "JOIN scopes c ON c.account=h.account JOIN directory_rooms d ON d.s=c.s "
        "WHERE h.account=? AND h.device=? AND d.binding=?",
        (account, device, binding),
    ).fetchone()
    if row is None:
        raise Rejected("wrong_binding")
    if not receipt:
        if not row["enabled"]:
            raise Rejected("scope_disabled")
        if not _fresh(row, now) or not row["present"] or row["generation"] != generation:
            raise Rejected("directory_stale")
        if instance is not None and row["instance"] != instance:
            raise Rejected("device_busy")
    return Scope(account, "group", row["peer"])
