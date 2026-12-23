"""Bounded device-side media work. Never journal original bytes, filenames or upload tickets."""
from __future__ import annotations

from hashlib import sha256

import httpx

from ..activity.trace_detail import MEDIA_REASONS
from ..contracts import Rejected, digest, identifier
from ..documents import formats
from ..media import audio, video
from ..media.library import MAX_BATCH, MAX_BYTES

LIMIT = 3
REFERENCE_MS = 30 * 60_000


def deferred(device, rows):
    """Both ends must have been observed locally in this binding and device generation."""
    if not isinstance(rows, list) or len(rows) > 8:
        raise Rejected("invalid_ticket")
    db, b = device.db, device.binding
    for row in rows:
        if not isinstance(row, dict) or row.get("kind") not in ("video", "image"):
            raise Rejected("invalid_ticket")
        key, question = identifier(row.get("source")), identifier(row.get("question"))
        kind = row["kind"]
        source = digest("recent", device.generation, kind, key)
        request = digest("recent", device.generation, "text", question)
        db.execute("BEGIN IMMEDIATE")
        try:
            if db.execute(
                "DELETE FROM photo_origins WHERE b=? AND fingerprint=? AND EXISTS "
                "(SELECT 1 FROM photo_origins p WHERE p.b=? AND p.fingerprint=? "
                "AND p.at BETWEEN photo_origins.at-? AND photo_origins.at)",
                (b, request, b, source, REFERENCE_MS),
            ).rowcount:
                part = (question, "clip:" + key) if kind == "video" else (key, "1")
                db.execute("INSERT OR IGNORE INTO media_uploads(b,source,part) VALUES(?,?,?)", (b, *part))
            db.commit()
        except BaseException:
            db.rollback()
            raise


def _clip(device, message, result):
    db, b = device.db, device.binding
    if message["kind"] == "video":
        mark = digest("clip", device.generation, message["actor"], message["key"])
        db.execute("INSERT OR IGNORE INTO photo_origins VALUES(?,?,?)", (b, mark, message["at"]))
    if message["kind"] != "text" or not (rows := result.get("clips")):
        return
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise Rejected("invalid_ticket")
    part = rows[0].get("part")
    if not isinstance(part, str) or not part.startswith("clip:"):
        raise Rejected("invalid_ticket")
    target = identifier(part[5:])
    if message.get("reply_to"):
        if target != message["reply_to"]:
            raise Rejected("invalid_ticket")
    else:
        mark = digest("clip", device.generation, message["actor"], target)
        if not db.execute("SELECT 1 FROM photo_origins WHERE b=? AND fingerprint=? AND at BETWEEN ? AND ?",
                          (b, mark, message["at"] - video.ADJACENT_MS, message["at"])).fetchone():
            return
    db.execute("INSERT OR IGNORE INTO media_uploads(b,source,part) VALUES(?,?,?)", (b, message["key"], part))


def accepted(device, message, result):
    source = message["key"]
    files = message["kind"] == "file"
    rows = result.get("files" if files else "media", [])
    allowed = ["1"] if message["kind"] == "image" else message.get("images", [])
    if files:
        allowed = [str(n+1) for n in range(len(message["files"]))]
    if (not isinstance(rows, list) or len(rows) > len(allowed)
            or any(not isinstance(r, dict) or r.get("part") not in allowed for r in rows)):
        raise Rejected("invalid_ticket")
    db, binding = device.db, device.binding
    db.execute("BEGIN IMMEDIATE")
    try:
        if message["kind"] in ("image", "video") or result.get("deferred_media"):
            db.execute("DELETE FROM photo_origins WHERE b=? AND at<?", (binding, message["at"] - REFERENCE_MS))
        if result.get("deferred_media") is True and (message["kind"] in ("image", "video")
                or message["kind"] == "text" and result.get("run") and not message.get("reply_to")):
            mark = digest("recent", device.generation, message["kind"], source)
            db.execute("INSERT OR IGNORE INTO photo_origins VALUES(?,?,?)", (binding, mark, message["at"]))
        _clip(device, message, result)
        retry = result.get("retry_photo")
        if (message["kind"] == "text" and message.get("addressed") and not message["text"].strip()
                and retry and isinstance(retry, str)):
            # The gateway cannot ask a device for a new source, another sender or a different part.
            mark = digest(device.generation, message["actor"], retry)
            if db.execute("DELETE FROM photo_origins WHERE b=? AND fingerprint=? AND at BETWEEN ? AND ?",
                          (binding, mark, message["at"] - 180_000, message["at"])).rowcount:
                db.execute("INSERT OR IGNORE INTO media_uploads(b,source,part) VALUES(?,?,'1')", (binding, retry))
        if rows:
            if message["kind"] == "image":
                db.execute("INSERT OR IGNORE INTO photo_origins VALUES(?,?,?)",
                           (binding, digest(device.generation, message["actor"], source), message["at"]))
            # Only retain the positions that the native source actually contained.
            queue = "file_uploads" if files else "media_uploads"
            db.executemany(f"INSERT OR IGNORE INTO {queue}(b,source,part) VALUES(?,?,?)",
                           ((binding, source, r["part"]) for r in rows))
        db.execute("DELETE FROM uploads WHERE b=? AND source=?", (binding, source))
        db.commit()
    except BaseException:
        db.rollback()
        raise


class Unavailable(dict):
    """An export may lack some or all parts. Only closed codes can travel to the host."""
    def __init__(self, reason, parts=(), *, retry=False):
        super().__init__(parts)
        self.reason = reason if reason in MEDIA_REASONS else "unavailable"
        self.retry = retry


def _send(device, ticket, data, channel="media", *, reason="not_downloaded"):
    try:
        if data:
            headers = {**device.headers(), "Content-Type": "application/octet-stream",
                       "X-V3-Ticket": ticket, "X-V3-SHA256": sha256(data).hexdigest()}
            result = device.http.post(channel, content=data, headers=headers)
            result.raise_for_status()
            if result.json().get("state") != "ready":
                raise Rejected("missing_ack")
        else:
            payload = {"ticket": ticket}
            if channel in ("media", "clips"):
                payload["reason"] = reason
            state = device.post(channel + "/unavailable", payload).get("state")
            if state not in ("ready", "unavailable"):
                raise Rejected("missing_ack")
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code not in (400, 409, 413):
            raise
        error = exc.response.json().get("error")
        if error in ("invalid_ticket", "media_conflict"):
            return
        if data and error in ("invalid_media", "invalid_audio", "media_limit", "too_large", "policy_denied"):
            reason = {"media_limit": "too_large", "too_large": "too_large", "policy_denied": "policy_denied"}
            return _send(device, ticket, None, channel, reason=reason.get(error, "invalid_file"))
        raise


def _next(device, queue):
    return device.db.execute(
        f"SELECT source,max(attempts),min(part) FROM {queue} WHERE b=? GROUP BY source "
        "ORDER BY min(part) LIKE 'clip:%' DESC,max(attempts),min(rowid) LIMIT 1", (device.binding,),
    ).fetchone()


def pending_clip(device):
    """The request and original video at the head of this device's export queue."""
    row = _next(device, "media_uploads")
    if row and row[2].startswith("clip:"):
        return row[0], row[2][5:]


def _source(device, *, documents, probe=False):
    """A UI probe can prune stale tickets but must not consume a native export attempt."""
    db, b = device.db, device.binding
    channel, queue = ("files", "file_uploads") if documents else ("media", "media_uploads")
    row = _next(device, queue)
    if not row:
        return
    key, attempts, first = row
    if not documents and first.startswith("clip:"):
        channel = "clips"
    if attempts > LIMIT:
        db.execute(f"DELETE FROM {queue} WHERE b=? AND source=?", (b, key))
        return
    if not probe:
        db.execute(f"UPDATE {queue} SET attempts=attempts+1 WHERE b=? AND source=?", (b, key))
    check = device.post(channel + "/pending", {"source": key})[channel]
    allowed = {r[0] for r in db.execute(f"SELECT part FROM {queue} WHERE b=? AND source=?", (b, key))}
    if not isinstance(check, list) or len(check) > 24:
        raise Rejected("invalid_ticket")
    tickets = {r["part"]: identifier(r["ticket"]) for r in check if r["part"] in allowed}
    if not tickets:
        db.execute(f"DELETE FROM {queue} WHERE b=? AND source=?", (b, key))
        return
    return channel, queue, key, attempts, tickets


def preview_pending(device):
    documents = bool(device.files_pending() and not pending_clip(device))
    source = _source(device, documents=documents, probe=True)
    if not source:
        return False
    if source[3] >= LIMIT:
        # A crashed last attempt only needs reconciliation, never a window.
        step(device, None, documents=documents)
        return False
    return True


def step(device, export, *, documents=False):
    """Reconcile one source. None allows a retry, a mapping is a final set of verified parts."""
    source = _source(device, documents=documents)
    if not source:
        return
    channel, queue, key, attempts, tickets = source
    db, b = device.db, device.binding
    per_file, batch = (formats.MAX_BYTES, formats.MAX_BATCH) if documents else (MAX_BYTES, MAX_BATCH)
    if channel == "clips":
        per_file = batch = video.INBOUND_BYTES
        target, paths = next(iter(tickets))[5:], ("video",)
    else:
        target, paths = key, tuple(tickets)
    try:
        files = export(target, paths) if attempts < LIMIT and export else {}
    except (OSError, ValueError, RuntimeError) as exc:
        files = Unavailable("timeout" if isinstance(exc, TimeoutError) else "unavailable", retry=True)
    if (files is None or getattr(files, "retry", False)) and attempts + 1 < LIMIT:
        return
    if not isinstance(files, dict):
        files = {}
    total = 0
    for path, ticket in tickets.items():
        data = files.get("video" if channel == "clips" else path)
        reason = getattr(files, "reason", "not_downloaded")
        if not isinstance(data, bytes) or not data:
            data = None
        elif len(data) > per_file or total + len(data) > batch:
            data, reason = None, "too_large"
        else:
            total += len(data)
        _send(device, ticket, data, channel, reason=reason)
        db.execute(f"DELETE FROM {queue} WHERE b=? AND source=? AND part=?", (b, key, path))
    db.execute(f"DELETE FROM {queue} WHERE b=? AND source=?", (b, key))


def voice_step(device, export):
    """Poll again before exporting. A lost ACK must not cause a second download."""
    db, b = device.db, device.binding
    rows = device.post("voice/pending", {}).get("voice")
    if (not isinstance(rows, list) or len(rows) > 8
            or any(not isinstance(r, dict) or set(r) != {"event", "actor", "ticket"} for r in rows)):
        raise Rejected("invalid_ticket")
    if not rows:
        db.execute("DELETE FROM voice_exports WHERE b=?", (b,))
        return False
    counts = dict(db.execute("SELECT fingerprint,attempts FROM voice_exports WHERE b=?", (b,)))
    candidates = [(identifier(r["event"]), identifier(r["actor"]), identifier(r["ticket"])) for r in rows]
    event, actor, ticket = min(candidates, key=lambda r: counts.get(digest(r[2]), 0))
    key = digest(ticket)
    attempts = counts.get(key, 0)
    db.execute("INSERT INTO voice_exports VALUES(?,?,1) ON CONFLICT(b,fingerprint) "
               "DO UPDATE SET attempts=attempts+1", (b, key))
    data = None
    if export and attempts < LIMIT:
        try:
            data = export(event, actor)
        except (OSError, ValueError, RuntimeError):
            pass
        if data is None and attempts + 1 < LIMIT:
            return True
    if not isinstance(data, bytes) or not 44 <= len(data) <= audio.MAX_WAV:
        data = None
    _send(device, ticket, data, "voice")
    db.execute("DELETE FROM voice_exports WHERE b=? AND fingerprint=?", (b, key))
    return True


def receive_video(device, packet, folder, *, filename="clip.mp4", with_sha=False):
    size, checksum = packet["size"], packet["sha256"]
    if (type(size) is not int or not 16 <= size <= video.MAX_SIZE
            or not isinstance(checksum, str) or len(checksum) != 64):
        raise Rejected("invalid_video")
    path = folder / filename
    value = sha256()
    with path.open("xb") as out:
        for offset in range(0, size, video.CHUNK):
            request = {"attempt": identifier(packet["attempt"]), "offset": offset}
            if with_sha:
                request["sha256"] = checksum
            expected = min(video.CHUNK, size-offset)
            with device.http.stream("POST", "outbox/chunk", json=request, headers=device.headers()) as response:
                response.raise_for_status()
                if (response.headers.get("content-type") != "application/octet-stream"
                        or response.headers.get("content-encoding", "identity") != "identity"
                        or response.headers.get("content-length") != str(expected)):
                    raise Rejected("invalid_chunk")
                count = 0
                for chunk in response.iter_bytes():
                    count += len(chunk)
                    if count > expected:
                        raise Rejected("invalid_chunk")
                    value.update(chunk)
                    out.write(chunk)
                if count != expected:
                    raise OSError("video_incomplete")
    if value.hexdigest() != checksum or path.stat().st_size != size:
        raise Rejected("invalid_checksum")
    with path.open("rb") as f:
        if f.read(12)[4:8] != b"ftyp":
            raise Rejected("invalid_video")
    return path
