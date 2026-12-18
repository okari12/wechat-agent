"""Bounded device-side image work. Never journal original bytes, filenames or upload tickets."""
from __future__ import annotations

from hashlib import sha256

import httpx

from .contracts import Rejected, identifier
from .media import MAX_BATCH, MAX_BYTES

LIMIT = 3


def accepted(device, message, result):
    source = message["key"]
    rows = result.get("media", [])
    allowed = ["1"] if message["kind"] == "image" else message.get("images", [])
    if (not isinstance(rows, list) or len(rows) > len(allowed)
            or any(not isinstance(r, dict) or r.get("part") not in allowed for r in rows)):
        raise Rejected("invalid_ticket")
    db, binding = device.db, device.binding
    db.execute("BEGIN IMMEDIATE")
    try:
        if rows:
            # Only retain the positions that the native source actually contained.
            db.executemany("INSERT OR IGNORE INTO media_uploads(b,source,part) VALUES(?,?,?)",
                           ((binding, source, r["part"]) for r in rows))
        db.execute("DELETE FROM uploads WHERE b=? AND source=?", (binding, source))
        db.commit()
    except BaseException:
        db.rollback()
        raise


def _send(device, ticket, data):
    try:
        if data:
            headers = {**device.headers(), "Content-Type": "application/octet-stream",
                       "X-V3-Ticket": ticket, "X-V3-SHA256": sha256(data).hexdigest()}
            result = device.http.post("media", content=data, headers=headers)
            result.raise_for_status()
            if result.json().get("state") != "ready":
                raise Rejected("missing_ack")
        else:
            state = device.post("media/unavailable", {"ticket": ticket}).get("state")
            if state not in ("ready", "unavailable"):
                raise Rejected("missing_ack")
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code not in (400, 409, 413):
            raise
        error = exc.response.json().get("error")
        if error in ("invalid_ticket", "media_conflict"):
            return
        if data and error in ("invalid_media", "media_limit", "too_large"):
            return _send(device, ticket, None)
        raise


def step(device, export):
    """Reconcile one source. None allows a retry, a mapping is a final set of verified parts."""
    db, b = device.db, device.binding
    row = db.execute(
        "SELECT source,max(attempts) FROM media_uploads WHERE b=? GROUP BY source "
        "ORDER BY max(attempts),min(rowid) LIMIT 1", (b,),
    ).fetchone()
    if not row:
        return
    key, attempts = row
    if attempts > LIMIT:
        db.execute("DELETE FROM media_uploads WHERE b=? AND source=?", (b, key))
        return
    db.execute("UPDATE media_uploads SET attempts=attempts+1 WHERE b=? AND source=?", (b, key))
    check = device.post("media/pending", {"source": key})["media"]
    allowed = {r[0] for r in db.execute("SELECT part FROM media_uploads WHERE b=? AND source=?", (b, key))}
    if not isinstance(check, list) or len(check) > 24:
        raise Rejected("invalid_ticket")
    tickets = {r["part"]: identifier(r["ticket"]) for r in check if r["part"] in allowed}
    if not tickets:
        db.execute("DELETE FROM media_uploads WHERE b=? AND source=?", (b, key))
        return
    try:
        files = export(key, tuple(tickets)) if attempts < LIMIT and export else {}
    except (OSError, ValueError, RuntimeError):
        files = None
    if files is None and attempts + 1 < LIMIT:
        return
    if not isinstance(files, dict):
        files = {}
    total = 0
    for path, ticket in tickets.items():
        data = files.get(path)
        if not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES or total + len(data) > MAX_BATCH:
            data = None
        if data:
            total += len(data)
        _send(device, ticket, data)
        db.execute("DELETE FROM media_uploads WHERE b=? AND source=? AND part=?", (b, key, path))
    db.execute("DELETE FROM media_uploads WHERE b=? AND source=?", (b, key))
