"""Short-lived, scoped group file tickets. Only the device supplies bytes, never a path."""
from __future__ import annotations

import json
from hashlib import sha256

from ..contracts import Rejected, encode, identifier, identity
from ..persistence.runtime import finish_run
from ..persistence.storage import capabilities, grant_version, policy
from ..policy import features
from . import formats

TTL = 900_000
UPLOAD_MS = 120_000
MAX_CACHE = 64 << 20


def permitted(db, scope, actor):
    p = policy(db, scope)
    return (p["kind"] == "group" and features.allowed(db, scope, "files")
            and "files.read" in capabilities(db, scope, actor))


def register(db, s, message, now):
    if not permitted(db, s, message.actor):
        return
    db.execute("DELETE FROM group_files WHERE expires<=?", (now,))
    db.executemany(
        "INSERT INTO group_files(s,event,part,ticket,ext,expires,policy,access) VALUES(?,?,?,?,?,?,?,?)",
        ((s, message.key, str(i), identity(), formats.extension(name), now + UPLOAD_MS,
          policy(db, s)["policy"], grant_version(db, s, message.actor))
         for i, name in enumerate(message.files, 1)),
    )


def _rows(db, s, event, now):
    rows = db.execute(
        "SELECT f.part,f.ticket,f.ext,f.sha,f.meta,f.private,f.expires,f.policy,f.access,e.actor,e.seq "
        "FROM group_files f JOIN events e ON e.s=f.s AND e.key=f.event "
        "WHERE f.s=? AND f.event=? AND NOT e.excluded ORDER BY f.part", (s, event)).fetchall()
    if not rows:
        return []
    actor = rows[0]["actor"]
    if not permitted(db, s, actor):
        return []
    rev, access = policy(db, s)["policy"], grant_version(db, s, actor)
    return rows if all(r["expires"] > now and r["policy"] == rev and r["access"] == access for r in rows) else []


def sources(db, run, event, now):
    """Only a deliberate reference or the immediately preceding own upload can bind a file."""
    if not run["request_key"].startswith("event:") or event.get("binding") or event.get("record"):
        return []
    s, actor = run["s"], run["actor"]
    if not permitted(db, s, actor):
        return []
    ref = event["reply_to"]
    if not ref:
        prior = db.execute(
            "SELECT key,kind,actor,at FROM events WHERE s=? AND seq<(SELECT seq FROM events WHERE s=? AND key=?) "
            "ORDER BY seq DESC LIMIT 1", (s, s, event["key"])).fetchone()
        if (not prior or prior["kind"] != "file" or prior["actor"] != actor
                or not 0 <= run["anchor"] - prior["at"] <= 180_000):
            return []
        ref = prior["key"]
    rows = _rows(db, s, ref, now)
    if not rows:
        return []
    row = rows[0]
    reset = db.execute("SELECT through_seq FROM conversation_resets WHERE s=? AND actor=?", (s, actor)).fetchone()
    if (row["seq"] > run["through_seq"] or reset and row["seq"] <= reset[0]
            or row["actor"] != actor and "history.read" not in capabilities(db, s, actor)):
        return []
    if any(not r["sha"] for r in rows):
        until = min(run["anchor"] + 15_000, *(r["expires"] for r in rows))
        if until <= now or any(r["sha"] is None for r in rows):
            raise Rejected("media_unavailable")
        db.execute("UPDATE runs SET ready=? WHERE s=? AND id=?", (until, s, run["id"]))
        finish_run(db, run, "queued", "waiting_media", now)
        db.execute("INSERT OR REPLACE INTO file_wait VALUES(?,?,?,?)", (s, run["id"], ref, run["revision"]))
        return None
    return [{"meta": json.loads(r["meta"]), "ticket": r["ticket"], "event": ref,
             "sha": r["sha"], "private": json.loads(r["private"])} for r in rows]


def verify(db, run, descriptor, now):
    if not any(r["ticket"] == descriptor["ticket"] and r["sha"] == descriptor["sha"]
               for r in _rows(db, run["s"], descriptor["event"], now)):
        raise Rejected("invalid_asset")


def read(db, run, descriptor, now):
    verify(db, run, descriptor, now)
    raw = db.execute("SELECT content FROM group_files WHERE s=? AND ticket=?",
                     (run["s"], descriptor["ticket"])).fetchone()[0]
    if not raw or sha256(raw).hexdigest() != descriptor["sha"]:
        raise Rejected("invalid_asset")
    return raw


def wake(db, s, event, now):
    if not db.execute("SELECT 1 FROM group_files WHERE s=? AND event=? AND sha=''", (s, event)).fetchone():
        db.execute("UPDATE runs SET ready=? WHERE s=? AND state='queued' AND reason='waiting_media' "
                   "AND id IN (SELECT run FROM file_wait WHERE s=? AND event=? AND revision=runs.revision)",
                   (now, s, s, event))


class Library:
    def __init__(self, store, clock):
        self.store, self.clock = store, clock

    def tickets(self, scope, event):
        with self.store.read() as db:
            rows = _rows(db, scope.key, identifier(event), self.clock())
            return [{"ticket": r["ticket"], "part": r["part"]} for r in rows if r["sha"] == ""]

    def _verify(self, db, s, ticket, guard):
        now = self.clock()
        if guard:
            guard(db, now)
        ref = db.execute("SELECT event FROM group_files WHERE s=? AND ticket=?", (s, identifier(ticket))).fetchone()
        if ref:
            for row in _rows(db, s, ref[0], now):
                if row["ticket"] == ticket:
                    return row, ref[0]
        raise Rejected("invalid_ticket")

    def unavailable(self, scope, ticket, *, guard=None):
        with self.store.write() as db:
            row, event = self._verify(db, scope.key, ticket, guard)
            if row["sha"]:
                return "ready"
            db.execute("UPDATE group_files SET sha=NULL WHERE s=? AND ticket=?", (scope.key, ticket))
            wake(db, scope.key, event, self.clock())
            return "unavailable"

    def upload(self, scope, ticket, raw, checksum, *, guard=None):
        if (not isinstance(raw, bytes) or not 0 < len(raw) <= formats.MAX_BYTES
                or sha256(raw).hexdigest() != checksum):
            raise Rejected("invalid_media")
        s = scope.key
        with self.store.read() as db:
            row, _ = self._verify(db, s, ticket, guard)
        if row["sha"] == checksum:
            return "ready"
        if row["sha"] != "":
            raise Rejected("media_conflict")
        doc = formats.inspect(row["ext"], raw)
        private = encode(sorted(doc.private()))
        with self.store.write() as db:
            row, event = self._verify(db, s, ticket, guard)
            if row["sha"] == checksum:
                return "ready"
            if row["sha"] != "":
                raise Rejected("media_conflict")
            total, batch = db.execute(
                "SELECT total(length(content)),total(CASE WHEN s=? AND event=? THEN length(content) END) "
                "FROM group_files", (s, event)).fetchone()
            if total + len(raw) > MAX_CACHE or batch + len(raw) > formats.MAX_BATCH:
                raise Rejected("media_limit")
            db.execute("UPDATE group_files SET sha=?,content=?,meta=?,private=?,expires=? WHERE s=? AND ticket=?",
                       (checksum, raw, encode(doc.info), private, self.clock()+TTL, s, ticket))
            wake(db, s, event, self.clock())
        return "ready"
