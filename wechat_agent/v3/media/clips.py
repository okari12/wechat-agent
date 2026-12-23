"""One incoming video per explicit turn. The durable event contains only [视频]."""
from __future__ import annotations

from hashlib import sha256

from ..contracts import Rejected, identifier, identity
from ..persistence.runtime import finish_run
from ..persistence.storage import capabilities, trace, valid
from . import video

WAIT_MS = 20_000
MAX_PENDING = 64 << 20


def source(db, scope, msg, through):
    """A native quote identifies the video. Without a quote, bind only an adjacent own upload."""
    if (msg.link or msg.text.lstrip().startswith("/") or not msg.text.strip()
            or not msg.addressed and ("@" in msg.text or "＠" in msg.text)):
        return None
    direct = msg.addressed or scope["kind"] == "dm"
    if not direct and not msg.reply_to:
        return None
    s = scope["s"]
    target = "key=?" if msg.reply_to else "seq=(SELECT max(seq) FROM events WHERE s=e.s AND seq<=?)"
    row = db.execute(
        "SELECT key,actor,at FROM events e WHERE s=? AND kind='video' AND origin='live' AND NOT excluded "
        "AND actor!=? AND seq<=? AND seq>coalesce((SELECT through_seq FROM conversation_resets "
        "WHERE s=e.s AND actor=?),0) AND " + target,
        (s, scope["account"], through, msg.actor, msg.reply_to or through),
    ).fetchone()
    if not row:
        return None
    recent_own = row["actor"] == msg.actor and 0 <= msg.at - row["at"] <= video.ADJACENT_MS
    if not (recent_own or direct and msg.reply_to):
        return None
    grants = capabilities(db, s, msg.actor)
    if "media.read" not in grants or row["actor"] != msg.actor and "history.read" not in grants:
        return None
    return row["key"]


def request(db, s, run, event, now, *, wait_ms=WAIT_MS):
    db.execute("INSERT INTO clip_inputs(s,run,event,ticket,expires) VALUES(?,?,?,?,?)",
               (s, run, event, identity(), now + wait_ms))


def bind(db, run, event):
    row = db.execute("SELECT event FROM clip_inputs WHERE s=? AND run=?", (run["s"], run["id"])).fetchone()
    if row:
        return dict(event, binding="video", reply_to=row[0])
    if run["revision"] == 1:
        photo = db.execute("SELECT m.event FROM media_refs m JOIN events e ON e.s=m.s AND e.key=m.event "
                           "WHERE m.s=? AND m.run=? AND e.kind='image' AND NOT e.excluded",
                           (run["s"], run["id"])).fetchone()
        if photo:
            return dict(event, binding="image", reply_to=photo[0])
    return event


def select(db, run, now, enabled):
    row = db.execute(
        "SELECT c.event,c.ticket,c.state,c.expires,e.actor FROM clip_inputs c "
        "JOIN events e ON e.s=c.s AND e.key=c.event WHERE c.s=? AND c.run=? AND NOT e.excluded",
        (run["s"], run["id"]),
    ).fetchone()
    if not row or not enabled:
        return [], {"video": {"state": "vision_unavailable"}}
    if row["state"] == "pending" and now < row["expires"]:
        db.execute("UPDATE runs SET ready=? WHERE s=? AND id=?", (row["expires"], run["s"], run["id"]))
        finish_run(db, run, "queued", "waiting_media", now)
        return None, None
    if row["state"] == "pending":
        trace(db, run["s"], run["id"], "clips", "unavailable", now, detail="timeout")
    return [row], {"video": {"state": "not_downloaded" if row["state"] == "pending" else row["state"]}}


def _active(db, s, run, now):
    row = db.execute("SELECT * FROM runs WHERE s=? AND id=? AND state IN ('queued','running') AND deadline>?",
                     (s, run, now)).fetchone()
    return row and valid(db, row, now=now) and "media.read" in capabilities(db, s, row["actor"])


class Inbox:
    """The ticket belongs to the requesting turn, not the media URL or the sender."""
    def __init__(self, store, clock):
        self.store, self.clock = store, clock

    def tickets(self, scope, question):
        s, now = scope.key, self.clock()
        with self.store.read() as db:
            row = db.execute(
                "SELECT c.event,c.run,c.ticket FROM clip_inputs c JOIN runs r ON c.s=r.s AND c.run=r.id "
                "WHERE c.s=? AND r.event=? AND c.state='pending' AND c.expires>?",
                (s, identifier(question), now),
            ).fetchone()
            if row and _active(db, s, row["run"], now):
                return [{"part": "clip:" + row["event"], "ticket": row["ticket"]}]
        return []

    def unavailable(self, scope, ticket, *, guard=None, reason="not_downloaded"):
        return self._settle(scope.key, ticket, None, "", guard, reason)

    def upload(self, scope, ticket, raw, checksum, *, guard=None):
        if (not isinstance(raw, bytes) or not 16 <= len(raw) <= video.INBOUND_BYTES or raw[4:8] != b"ftyp"
                or sha256(raw).hexdigest() != checksum):
            raise Rejected("invalid_media")
        return self._settle(scope.key, ticket, raw, checksum, guard)

    def _settle(self, s, ticket, raw, checksum, guard, reason=None):
        with self.store.write() as db:
            now = self.clock()
            if guard:
                guard(db, now)
            row = db.execute("SELECT run,expires,state,sha FROM clip_inputs WHERE s=? AND ticket=?",
                             (s, identifier(ticket))).fetchone()
            if not row or row["expires"] <= now or not _active(db, s, row["run"], now):
                raise Rejected("invalid_ticket")
            if row["state"] != "pending":
                if raw and checksum != row["sha"]:
                    raise Rejected("media_conflict")
                return "ready" if row["sha"] else "unavailable"
            if raw:
                used = db.execute("SELECT total(length(content)) FROM clip_inputs").fetchone()[0]
                if (len(raw) > video.settings(db, s).source_limit(True) or used + len(raw) > MAX_PENDING):
                    raise Rejected("media_limit")
            trace(db, s, row["run"], "clips", "ready" if raw else "unavailable", now,
                  detail={"bytes": len(raw)} if raw else {"reason": reason})
            db.execute("UPDATE clip_inputs SET state=?,sha=?,content=? WHERE s=? AND ticket=?",
                       ("ready" if raw else "not_downloaded", checksum, raw, s, ticket))
            db.execute("UPDATE runs SET ready=? WHERE s=? AND id=? AND state='queued' AND reason='waiting_media'",
                       (now, s, row["run"]))
            return "ready" if raw else "unavailable"
