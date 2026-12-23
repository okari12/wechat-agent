"""Private, content-addressed files. A short-lived ticket is bound to one source position."""
from __future__ import annotations

import os
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from ..activity.trace_detail import MEDIA_REASONS, packed
from ..contracts import Rejected, digest, identifier, identity
from ..persistence.storage import grant_version, invalidate, policy, trace, valid
from ..policy import features
from . import image_index

MAX_BYTES = 8 << 20
MAX_BATCH = 24 << 20
UPLOAD_MS = 120_000
MAX_PIXELS = 24_000_000
FORMAT = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp", "GIF": "image/gif"}
VECTOR = image_index.VECTOR


def enabled(db, s):
    return bool(db.execute("SELECT 1 FROM media_policy WHERE s=? AND enabled", (s,)).fetchone())


def register(db, s, message, now):
    parts = ("1",) if message.kind == "image" else message.images
    if not parts:
        return
    config = db.execute("SELECT generation FROM media_policy WHERE s=? AND enabled", (s,)).fetchone()
    if config:
        db.executemany(
            "INSERT INTO media(s,event,ordinal,part,ticket,expires,state,generation,incomplete) "
            "VALUES(?,?,?,?,?,?,'pending',?,?)",
            ((s, message.key, i, path, identity(), now + UPLOAD_MS, config[0], int(message.images_incomplete))
             for i, path in enumerate(parts, 1)),
        )


def candidates(db, run, events, grants):
    """Take the input snapshot, including unavailable positions. Never fill gaps with later images."""
    if events[0].get("binding") == "text":
        return False, []
    ref = next((e["reply_to"] for e in reversed(events) if e["reply_to"]), "")
    args = (run["s"], run["through_seq"], run["actor"], int("history.read" in grants), run["actor"])
    query = (
        "SELECT e.key,e.actor,e.kind,e.at,e.seq FROM events e WHERE e.s=? AND e.seq<=? "
        "AND (e.actor=? OR ?) AND NOT e.excluded AND e.kind IN ('image','card') "
        "AND e.seq>coalesce((SELECT through_seq FROM conversation_resets WHERE s=e.s AND actor=?),0) "
        "AND EXISTS (SELECT 1 FROM media m WHERE m.s=e.s AND m.event=e.key) "
    )
    if ref:
        return True, db.execute(query + "AND e.key=?", (*args, ref)).fetchall()
    own = db.execute(
        query + "AND e.actor=? AND e.at BETWEEN ? AND ? ORDER BY e.at DESC,e.seq DESC LIMIT 9",
        (*args, run["actor"], run["anchor"]-180_000, run["anchor"]+60_000),
    ).fetchall()
    if own or "history.read" not in grants:
        return False, own
    return False, db.execute(
        query + "AND e.at BETWEEN ? AND ? ORDER BY e.at DESC,e.seq DESC LIMIT 2",
        (*args, run["anchor"]-300_000, run["anchor"]+60_000),
    ).fetchall()


def hints(db, run, events, grants):
    quoted, rows = candidates(db, run, events, grants)
    if not rows:
        return {"quoted": quoted, "count": 0}
    card = rows[0]["kind"] == "card"
    if card:
        count = db.execute("SELECT COUNT(*) FROM media WHERE s=? AND event=?", (run["s"], rows[0]["key"])).fetchone()[0]
    else:
        count = next((i for i, e in enumerate(rows) if e["kind"] != "image"), len(rows))
    return {"quoted": quoted, "own": rows[0]["actor"] == run["actor"], "forward": card, "count": count}


def inspect_bytes(data, *, vector=False):
    if not isinstance(data, bytes) or not 1 <= len(data) <= MAX_BYTES:
        raise Rejected("invalid_media")
    from PIL import Image
    try:
        with Image.open(BytesIO(data), formats=tuple(FORMAT)) as image:
            if image.width * image.height > MAX_PIXELS or max(image.size) > 16384:
                raise Rejected("invalid_media")
            mime = FORMAT[image.format]
            image.verify()
        with Image.open(BytesIO(data), formats=tuple(FORMAT)) as image:
            image.load()
            descriptor = image_index.describe(image) if vector else b""
        return mime, descriptor
    except (KeyError, Image.DecompressionBombError, OSError, ValueError, SyntaxError, OverflowError):
        raise Rejected("invalid_media") from None


def _path(root: Path, s, sha):
    return root / f"v3-media-{digest(s, sha)}.image"


def load(root, s, sha):
    file = _path(root, s, sha)
    try:
        if file.is_symlink() or not file.is_file() or not 1 <= file.stat().st_size <= MAX_BYTES:
            raise Rejected("media_unavailable")
        with file.open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES or sha256(data).hexdigest() != sha:
            raise Rejected("media_unavailable")
        return data
    except OSError:
        raise Rejected("media_unavailable") from None


def renew_photo(db, s, event, run, now, *, historical=False):
    """A fresh binding can reopen a failed position. Never replace an in-flight ticket."""
    if not features.allowed(db, s, "vision"):
        return
    ticket = identity()
    if db.execute(
        "UPDATE media SET ticket=?,expires=?,state='pending',reason='' WHERE s=? AND event=? AND ordinal=1 "
        "AND (state='unavailable' OR (state='pending' AND expires<=?)) "
        "AND generation=(SELECT generation FROM media_policy WHERE s=? AND enabled) "
        "AND (? OR NOT EXISTS(SELECT 1 FROM media_renewals WHERE s=? AND event=?))",
        (ticket, now + 35_000, s, event, now, s, historical, s, event),
    ).rowcount:
        if historical:
            if not db.execute("UPDATE media_refs SET ticket=? WHERE s=? AND run=? AND event=?",
                              (ticket, s, run, event)).rowcount:
                raise Rejected("access_changed")
        else:
            db.execute("INSERT INTO media_renewals VALUES(?,?,?)", (s, event, run))


def renewal_valid(db, s, event, now):
    run = db.execute("SELECT r.* FROM media_refs x JOIN media m USING(s,event,ticket) "
                     "JOIN runs r ON r.s=x.s AND r.id=x.run WHERE x.s=? AND x.event=? "
                     "UNION ALL SELECT r.* FROM media_renewals m JOIN runs r ON r.s=m.s AND r.id=m.run "
                     "WHERE m.s=? AND m.event=? LIMIT 1", (s, event, s, event)).fetchone()
    return not run or (run["state"] in ("queued", "running") and run["deadline"] > now
                       and run["revision"] == 1 and valid(db, run))


def _ticket(db, s, ticket, now):
    policy(db, s)
    row = db.execute(
        "SELECT m.*,p.indexing FROM media m JOIN events e ON m.s=e.s AND m.event=e.key "
        "JOIN media_policy p ON m.s=p.s AND m.generation=p.generation "
        "WHERE m.s=? AND m.ticket=? AND p.enabled AND NOT e.excluded", (s, identifier(ticket)),
    ).fetchone()
    if not row or (row["state"] == "pending" and
                   (now >= row["expires"] or not renewal_valid(db, s, row["event"], now))):
        raise Rejected("invalid_ticket")
    return row


def record_gap(db, s, rid, row, now):
    """A device failure can precede the question that eventually references this image."""
    seq = db.execute("SELECT seq FROM events WHERE s=? AND key=?", (s, row["event"])).fetchone()[0]
    detail = {"event_seq": seq, "ordinal": row["ordinal"], "reason": row["reason"]}
    if not db.execute("SELECT 1 FROM trace WHERE s=? AND run=? AND stage='media' AND detail=?",
                      (s, rid, packed(detail))).fetchone():
        trace(db, s, rid, "media", "unavailable", now, detail=detail)


def _finish(db, row, state, sha, now, reason=""):
    db.execute("UPDATE media SET state=?,sha=?,reason=? WHERE s=? AND ticket=?",
               (state, sha, reason, row["s"], row["ticket"]))
    if reason:
        key = row["s"], row["event"]
        for (rid,) in db.execute(
            "SELECT run FROM media_wait WHERE s=? AND event=? AND ordinal=? "
            "UNION SELECT run FROM media_renewals WHERE s=? AND event=? "
            "UNION SELECT id FROM runs WHERE s=? AND event=?",
            (*key, row["ordinal"], *key, *key),
        ):
            record_gap(db, row["s"], rid, dict(row, reason=reason), now)
    db.execute(
        "UPDATE runs SET ready=? WHERE s=? AND state='queued' AND id IN "
        "(SELECT run FROM media_wait WHERE s=? AND event=? AND ordinal=?) AND NOT EXISTS "
        "(SELECT 1 FROM media_wait w JOIN media m ON m.s=w.s AND m.event=w.event AND m.ordinal=w.ordinal "
        "WHERE w.s=runs.s AND w.run=runs.id AND m.state='pending' AND m.expires>?)",
        (now, row["s"], row["s"], row["event"], row["ordinal"], now),
    )


def configure(db, s, *, enabled, indexing="off"):
    if type(enabled) is not bool or indexing not in ("off", "new", "all") or not enabled and indexing != "off":
        raise Rejected("invalid_media_policy")
    policy(db, s)
    if db.execute(
        "INSERT INTO media_policy VALUES(?,?,?,1) ON CONFLICT(s) DO UPDATE SET enabled=excluded.enabled,"
        "indexing=excluded.indexing,generation=generation+(enabled!=excluded.enabled) "
        "WHERE enabled!=excluded.enabled OR indexing!=excluded.indexing", (s, int(enabled), indexing)
    ).rowcount:
        invalidate(db, s)
    if not enabled:
        features.pause_image_watches(db, s)
        db.execute("UPDATE media SET state='disabled' WHERE s=? AND state='pending'", (s,))
    if indexing == "off":
        db.execute("DELETE FROM media_vectors WHERE s=?", (s,))
        db.execute("DELETE FROM media_gaps WHERE s=?", (s,))


def _stamp(path):
    try:
        stat = path.lstat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_mode
    except OSError:
        return None


def _access(db, s, actor):
    row = policy(db, s)
    return row["policy"], row["memory"], grant_version(db, s, actor)


def _record_missing(store, s, actor, version, missing):
    with store.write(background=True) as db:
        if db is None or _access(db, s, actor) != version:
            return
        if not db.execute("SELECT 1 FROM media_policy WHERE s=? AND enabled AND indexing!='off'", (s,)).fetchone():
            return
        for sha, stamp in missing.items():
            # A concurrent verified upload atomically replaces the file. Never discard its new vector.
            if _stamp(_path(store.root, s, sha)) != stamp:
                continue
            db.execute("DELETE FROM media_vectors WHERE s=? AND sha=?", (s, sha))
            db.execute("INSERT OR IGNORE INTO media_gaps VALUES(?,?,?)", (s, sha, VECTOR))


def load_for_run(store, run, sha):
    s = run["s"]
    stamp = _stamp(_path(store.root, s, sha))
    try:
        return load(store.root, s, sha)
    except Rejected:
        version = run["policy"], run["memory"], run["access"]
        _record_missing(store, s, run["actor"], version, {sha: stamp})
        raise


def lookup(store, s, actor, event, ordinal, *, limit=5, through=None):
    """Check only authorized candidates. Never return paths, digests or unverified visual guesses."""
    with store.read() as db:
        ref, items = image_index.candidates(db, s, actor, event, ordinal, limit=limit, through=through)
        version = _access(db, s, actor)
    available, missing = set(), {}
    remaining = MAX_BATCH
    partial = False
    for source in (ref, *items):
        sha = source["sha"]
        if sha in available or sha in missing:
            continue
        if source["size"] > remaining:
            partial = True
            continue
        remaining -= source["size"]
        stamp = _stamp(_path(store.root, s, sha))
        try:
            if stamp and stamp[2] != source["size"]:
                raise Rejected("media_unavailable")
            load(store.root, s, sha)
        except Rejected:
            missing[sha] = stamp
        else:
            available.add(sha)
        if sha == ref["sha"] and sha in missing:
            break
    if missing:
        _record_missing(store, s, actor, version, missing)
    with store.read() as db:
        if _access(db, s, actor) != version:
            raise Rejected("access_changed")
    hits = []
    for hit in items:
        readable = hit.pop("sha") in available
        del hit["size"]
        if readable or hit["match"] == "exact":
            hits.append(dict(hit, readable=readable))
    return ref["sha"] in available, hits, partial


class Library:
    def __init__(self, store, clock):
        self.store, self.clock = store, clock

    def configure(self, scope, *, enabled, indexing="off"):
        with self.store.write() as db:
            configure(db, scope.key, enabled=enabled, indexing=indexing)

    def status(self, scope):
        with self.store.read() as db:
            return image_index.status(db, scope.key, self.clock())

    def reindex(self, scope, *, batch=4):
        return image_index.reindex(self, scope.key, batch, load, inspect_bytes)

    def similar(self, scope, actor, event, ordinal=1, *, limit=5):
        return lookup(self.store, scope.key, actor, event, ordinal, limit=limit)[1]

    def tickets(self, scope, event):
        with self.store.read() as db:
            s = scope.key
            policy(db, s)
            if not renewal_valid(db, s, identifier(event), self.clock()):
                return []
            rows = db.execute(
                "SELECT m.ordinal,m.part,m.ticket,m.expires FROM media m JOIN events e ON e.s=m.s AND e.key=m.event "
                "JOIN media_policy p ON m.s=p.s AND m.generation=p.generation "
                "WHERE m.s=? AND m.event=? AND m.state='pending' AND NOT e.excluded AND p.enabled AND m.expires>? "
                "ORDER BY m.ordinal", (s, identifier(event), self.clock()),
            )
            return [dict(row) for row in rows]

    def unavailable(self, scope, ticket, *, guard=None, reason="not_downloaded"):
        if not isinstance(reason, str) or reason not in MEDIA_REASONS:
            raise Rejected("invalid_reason")
        with self.store.write() as db:
            now = self.clock()
            if guard:
                guard(db, now)
            row = _ticket(db, scope.key, ticket, now)
            if row["state"] == "pending":
                _finish(db, row, "unavailable", "", now, reason)
                return "unavailable"
            return row["state"]

    def upload(self, scope, ticket, data, sha, *, guard=None):
        s = scope.key
        if not isinstance(data, bytes) or len(data) > MAX_BYTES or sha256(data).hexdigest() != sha:
            raise Rejected("invalid_media")
        with self.store.read() as db:
            now = self.clock()
            if guard:
                guard(db, now)
            current = _ticket(db, s, ticket, now)
            if current["state"] != "pending":
                if current["state"] == "ready" and current["sha"] == sha:
                    return "ready"
                raise Rejected("media_conflict")
            exists = db.execute("SELECT 1 FROM media_vectors WHERE s=? AND sha=? AND version=?", (s, sha, VECTOR))
            need_vector = current["indexing"] != "off" and not exists.fetchone()
        mime, descriptor = inspect_bytes(data, vector=need_vector)
        temp = _path(self.store.root, s, identity()).with_suffix(".part")
        try:
            with temp.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            with self.store.write() as db:
                now = self.clock()
                if guard:
                    guard(db, now)
                current = _ticket(db, s, ticket, now)
                if current["state"] != "pending":
                    if current["state"] == "ready" and current["sha"] == sha:
                        return "ready"
                    raise Rejected("media_conflict")
                size = db.execute(
                    "SELECT COALESCE(SUM(f.size),0) FROM media m JOIN media_files f ON m.s=f.s AND m.sha=f.sha "
                    "WHERE m.s=? AND m.event=? AND m.state='ready'", (s, current["event"]),
                ).fetchone()[0]
                if size + len(data) > MAX_BATCH:
                    raise Rejected("media_limit")
                temp.replace(_path(self.store.root, s, sha))
                db.execute("INSERT OR IGNORE INTO media_files VALUES(?,?,?,?,?)", (s, sha, len(data), mime, now))
                db.execute("DELETE FROM media_gaps WHERE s=? AND sha=?", (s, sha))
                if current["indexing"] != "off" and descriptor:
                    db.execute("INSERT OR IGNORE INTO media_vectors VALUES(?,?,?,?)", (s, sha, VECTOR, descriptor))
                _finish(db, current, "ready", sha, now)
            return "ready"
        finally:
            temp.unlink(missing_ok=True)
