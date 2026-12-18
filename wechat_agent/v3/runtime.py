"""Durable intake, execution ownership and model budget. No external I/O in write locks."""
from __future__ import annotations

from dataclasses import asdict
from itertools import islice

from . import burst, media, participation, share_sources, voice, watches
from .contracts import Message, Rejected, Scope, digest, encode, identity
from .history import LIVE_MS, classify
from .storage import grant_version, policy, trace, valid

RUN_LIMIT = 3
MODEL_LIMIT = 6
LEASE_MS = 120_000
TURN_MS = LIVE_MS
PUBLIC_ACTIONS = ("read_share", "inspect_share", "forward_share", "search")
_RESUMABLE = ("waiting_media", "waiting_report", "waiting_voice", "waiting_share")
_WAIT_SQL = "(" + ",".join("?" for _ in _RESUMABLE) + ")"


class Deferred(Exception):
    """The run has released its lease and recorded a durable wakeup."""


def _accept(db, s, message: Message, now, backfill, *, amendment=False, allow_auto=False, quiet=0):
    checksum = digest(asdict(message))
    prior = db.execute("SELECT digest FROM events WHERE s=? AND key=?", (s, message.key)).fetchone()
    if prior:
        if prior["digest"] != checksum:
            raise Rejected("source_conflict")
        row = db.execute("SELECT id FROM runs WHERE s=? AND event=? "
                         "UNION ALL SELECT run FROM amendments WHERE s=? AND event=? "
                         "UNION ALL SELECT run FROM fragments WHERE s=? AND event=?",
                         (s, message.key, s, message.key, s, message.key)).fetchone()
        return row["id"] if row else None
    scope = policy(db, s)
    fresh = not backfill and now - TURN_MS < message.at <= now + 60_000 and message.actor != scope["account"]
    spoken = message.kind == "voice" and fresh and not amendment and voice.enabled(db, s, "input")
    request = ((spoken or message.kind == "text" and bool(message.text.strip()))
               and (message.addressed or scope["kind"] == "dm"))
    accepted = request and fresh
    # Unreviewed native captions must not enter the ordinary quote, report or memory path.
    body = "[语音]" if message.kind == "voice" else "[分享卡片]" if message.link else message.text
    # Native backfills can label our own sent text as ordinary chat.
    kind = "bot" if message.actor == scope["account"] else message.kind
    category, characters = classify(kind, "" if message.kind == "voice" and not message.text.strip() else body)
    cursor = db.execute(
        "INSERT INTO events(s,key,digest,actor,author,body,at,received,kind,origin,reply_to,request,"
        "category,characters) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (s, message.key, checksum, message.actor, message.author, body, message.at, now, message.kind,
         "history" if backfill else "live", message.reply_to, int(request), category, characters),
    )
    if fresh and not amendment:
        if burst.take_address(db, scope, message, now) and (message.kind == "text" or spoken):
            request = accepted = True
            db.execute("UPDATE events SET request=1 WHERE s=? AND key=?", (s, message.key))
        if merged := burst.merge(db, scope, message, cursor.lastrowid, now, quiet):
            return merged
    can_auto = share_sources.register(db, s, message)
    auto = allow_auto and can_auto and fresh and not request and not amendment and not message.reply_to
    if fresh:
        media.register(db, s, message, now)
    if amendment and not accepted:
        raise Rejected("invalid_amendment")
    mode = ""
    if fresh and scope["kind"] == "group" and not (accepted or amendment):
        watched = watches.observe(db, scope, message, category, cursor.lastrowid, now)
        if not auto and not watched:
            mode = participation.choose(db, s, message, cursor.lastrowid, now)
    ambient = bool(spoken and not accepted and voice.settings(db, s)["transcribe_all"])
    if amendment or not (accepted or auto or mode or ambient):
        return None
    run = identity()
    prefix = "join:" if mode else "auto-share:" if auto else "event:"
    if spoken:
        prefix = "ambient:" if ambient else "voice:"
    wait = quiet if accepted and burst.short(message) else 0
    db.execute(
        "INSERT INTO runs(s,id,request_key,actor,event,anchor,through_seq,policy,memory,access,state,ready,deadline)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,'queued',?,?)",
        (s, run, prefix + message.key, message.actor, message.key, now, cursor.lastrowid - 1,
         scope["policy"], scope["memory"], grant_version(db, s, message.actor), now + wait, now + TURN_MS),
    )
    if spoken:
        voice.request(db, s, run, message.key, "ambient" if ambient else "direct", now)
    elif accepted:
        # Only a new direct request from the same author can be a live correction.
        db.execute(
            "INSERT INTO run_links(s,child,parent,kind) "
            "SELECT s,?,id,'candidate' FROM runs WHERE s=? AND actor=? AND state='running' "
            "AND request_key LIKE 'event:%' AND job IS NULL AND (?='' OR event=?) "
            "AND deadline>? AND policy=? AND memory=? AND access=? ORDER BY rowid DESC LIMIT 1",
            (run, s, message.actor, message.reply_to, message.reply_to, now, scope["policy"],
             scope["memory"], grant_version(db, s, message.actor)),
        )
    if mode:
        db.execute("INSERT INTO participation_runs VALUES(?,?,?,?)", (s, run, mode, now))
        trace(db, s, run, "admission", mode, now)
    if wait:
        db.execute("UPDATE runs SET reason='collecting' WHERE s=? AND id=?", (s, run))
    if auto:
        db.execute("UPDATE runs SET decision=? WHERE s=? AND id=?", (encode({"action": "read_share"}), s, run))
    trace(db, s, run, "input", "auto_share" if auto else "received", now)
    return run


def outcome(states):
    if not states:
        return "none"
    if "uncertain" in states:
        return "uncertain"
    if all(state == "confirmed" for state in states):
        return "confirmed"
    if "confirmed" in states:
        return "partial"
    if any(state in ("leased", "pending", "submitting") for state in states):
        return "pending"
    return "failed"


class Intake:
    def __init__(self, store, clock, *, merge_ms=burst.QUIET_MS):
        if type(merge_ms) is not int or not 0 <= merge_ms <= burst.HARD_MS:
            raise ValueError("invalid_merge_ms")
        self.merge_ms = merge_ms
        self.store = store
        self.clock = clock

    def receive(self, scope: Scope, message: Message, *, guard=None):
        with self.store.write() as db:
            now = self.clock()
            if guard:
                guard(db, now)
            return _accept(db, scope.key, message, now, False,
                           allow_auto=getattr(self, "web", None) is not None, quiet=self.merge_ms)

    def amend(self, scope, run_id, revision, message: Message):
        """Bind an explicit same-author correction without resetting the deadline or call budget."""
        if type(revision) is not int or revision < 1:
            raise Rejected("stale_run")
        s = scope.key
        with self.store.write() as db:
            now = self.clock()
            previous = db.execute(
                "SELECT a.run,a.revision,e.digest FROM amendments a JOIN events e ON e.s=a.s AND e.key=a.event "
                "WHERE a.s=? AND a.event=?", (s, message.key),
            ).fetchone()
            if previous:
                if (previous["run"] != run_id or previous["revision"] != revision + 1
                        or previous["digest"] != digest(asdict(message))):
                    raise Rejected("source_conflict")
                return previous["revision"]
            run = db.execute(
                "SELECT * FROM runs WHERE s=? AND id=? AND actor=? AND revision=? AND job IS NULL "
                "AND state IN ('queued','running') AND attempts<? AND deadline>?",
                (s, run_id, message.actor, revision, RUN_LIMIT, now),
            ).fetchone()
            if (not run or revision >= RUN_LIMIT or share_sources.automatic(run) or participation.candidate(run)
                    or run["request_key"].startswith("ambient:") or not valid(db, run)):
                raise Rejected("stale_run")
            if db.execute("SELECT 1 FROM events WHERE s=? AND key=?", (s, message.key)).fetchone():
                raise Rejected("source_conflict")
            _accept(db, s, message, now, False, amendment=True)
            revise(db, run, message.key, now)
            return revision + 1

    def status(self, scope, actor, run_id):
        """Return only bounded codes, timestamps and counters, with no message text."""
        s = scope.key
        with self.store.read() as db:
            policy(db, s)
            row = db.execute("SELECT state,reason,attempts,model_calls,revision FROM runs WHERE s=? AND id=? AND actor=?",
                             (s, run_id, actor)).fetchone()
            if row is None:
                raise Rejected("run_not_found")
            timeline = [dict(e) for e in db.execute(
                "SELECT stage,code,at,tokens_in,tokens_out FROM trace WHERE s=? AND run=? ORDER BY seq",
                (s, run_id),
            )]
            delivery = [e[0] for e in db.execute(
                "SELECT state FROM outbox WHERE s=? AND run=? ORDER BY part", (s, run_id),
            )]
            link = db.execute("SELECT parent FROM run_links WHERE s=? AND child=?", (s, run_id)).fetchone()
            result = outcome(delivery)
            if (result == "confirmed" and len(delivery) > 1
                    and any(t["code"] in ("image_fallback", "video_fallback") for t in timeline)):
                result = "partial"
            return dict(row, trace=timeline, delivery=delivery, outcome=result, parent=link[0] if link else None)

    def cancel(self, scope, actor, run_id):
        """Cancel one uncommitted request. Changing a schedule is a separate command."""
        with self.store.write() as db:
            return cancel(db, scope, actor, run_id, self.clock())

    def backfill(self, scope, messages, *, guard=None):
        data = iter(messages)
        while batch := list(islice(data, 128)):
            with self.store.write() as db:
                now = self.clock()
                if guard:
                    guard(db, now)
                for msg in batch:
                    _accept(db, scope.key, msg, now, True)


def revise(db, run, event, now):
    s, run_id, revision = run["s"], run["id"], run["revision"]
    db.execute("INSERT INTO amendments VALUES(?,?,?,?)", (s, run_id, revision + 1, event))
    db.execute("UPDATE runs SET state='queued',revision=revision+1,decision=NULL,lease=NULL,"
               "until_ms=NULL,ready=?,reason='' WHERE s=? AND id=?", (now, s, run_id))
    db.execute("DELETE FROM media_wait WHERE s=? AND run=?", (s, run_id))
    db.execute("DELETE FROM voice_requests WHERE s=? AND run=? AND mode='quote'", (s, run_id))
    db.execute("DELETE FROM run_links WHERE s=? AND child=?", (s, run_id))
    db.execute("DELETE FROM reports WHERE s=? AND id=?", (s, run_id))
    trace(db, s, run_id, "input", "amended", now)


def inputs(db, run):
    rows = db.execute(
        "SELECT body,excluded,reply_to,1 AS revision,key,seq FROM events WHERE s=? AND key=? "
        "UNION ALL SELECT e.body,e.excluded,e.reply_to,a.revision,e.key,e.seq FROM amendments a "
        "JOIN events e ON e.s=a.s AND e.key=a.event WHERE a.s=? AND a.run=? ORDER BY revision",
        (run["s"], run["event"], run["s"], run["id"]),
    ).fetchall()
    if len(rows) != run["revision"] or any(r["excluded"] for r in rows):
        raise Rejected("access_changed")
    first = burst.attach(db, run["s"], run["id"], rows[0])
    if run["request_key"].startswith("voice:"):
        source = db.execute("SELECT transcript FROM voice_sources WHERE s=? AND event=? AND state='done'",
                            (run["s"], run["event"])).fetchone()
        if not source:
            raise Rejected("voice_unavailable")
        first["body"] = source[0]
    return [first, *(dict(row) for row in rows[1:])]


def finish_run(db, row, state, reason, now):
    db.execute("UPDATE runs SET state=?,reason=?,lease=NULL,until_ms=NULL WHERE s=? AND id=?",
               (state, reason, row["s"], row["id"]))
    if state != "queued":
        db.execute("DELETE FROM media_wait WHERE s=? AND run=?", (row["s"], row["id"]))
        db.execute("UPDATE clues SET terms='[]' WHERE s=? AND run=?", (row["s"], row["id"]))
    trace(db, row["s"], row["id"], "run", reason, now)


def claim_run(db, now, *, lane=None):
    if lane not in (None, "chat", "share"):
        raise ValueError("invalid_lane")
    selector, args = "", ()
    if lane:
        names = ",".join("?" for _ in PUBLIC_ACTIONS)
        selector = f"AND (coalesce(json_extract(r.decision,'$.action'),'') IN ({names}))=? "
        args = (*PUBLIC_ACTIONS, int(lane == "share"))
    # Retry only abandoned generation. Committed work belongs to the outbox.
    stale = db.execute("SELECT * FROM runs WHERE (state='running' AND until_ms<=?) "
                       "OR (state IN ('queued','running') AND deadline<=?)", (now, now)).fetchall()
    for row in stale:
        if row["deadline"] <= now:
            finish_run(db, row, "expired", "deadline", now)
        elif row["attempts"] >= RUN_LIMIT:
            finish_run(db, row, "failed", "attempt_limit", now)
        else:
            finish_run(db, row, "queued", "recovered", now)
    while True:
        row = db.execute(
            f"SELECT * FROM runs r WHERE state='queued' AND ready<=? AND (attempts<? OR reason IN {_WAIT_SQL}) {selector}"
            "AND NOT EXISTS(SELECT 1 FROM runs other WHERE other.s=r.s AND other.job=r.job AND other.state='running') "
            "AND NOT EXISTS(SELECT 1 FROM runs prev WHERE prev.s=r.s AND prev.actor=r.actor "
            "AND prev.state IN ('queued','running') AND prev.rowid<r.rowid "
            f"AND (prev.state!='queued' OR prev.reason NOT IN {_WAIT_SQL}) "
            "AND prev.job IS NULL AND r.job IS NULL) ORDER BY ready,rowid LIMIT 1",
            (now, RUN_LIMIT, *_RESUMABLE, *args, *_RESUMABLE),
        ).fetchone()
        if not row:
            return None
        if not valid(db, row):
            finish_run(db, row, "cancelled", "access_changed", now)
            continue
        token = identity()
        resume = row["reason"] in _RESUMABLE
        db.execute("UPDATE runs SET state='running',attempts=attempts+?,lease=?,until_ms=?,reason='' "
                   f"WHERE s=? AND id=? AND state='queued' AND (attempts<? OR reason IN {_WAIT_SQL})",
                   (int(not resume), token, min(now + LEASE_MS, row["deadline"]), row["s"], row["id"], RUN_LIMIT, *_RESUMABLE))
        trace(db, row["s"], row["id"], "run", "resumed" if resume else "claimed", now)
        return dict(db.execute("SELECT * FROM runs WHERE s=? AND id=?", (row["s"], row["id"])).fetchone())


def check_lease(db, run, now):
    row = db.execute("SELECT * FROM runs WHERE s=? AND id=? AND state='running' AND lease=? "
                     "AND revision=? AND until_ms>? AND deadline>?",
                     (run["s"], run["id"], run["lease"], run["revision"], now, now)).fetchone()
    if not row:
        raise Rejected("lease_lost")
    if not valid(db, row):
        raise Rejected("access_changed")
    return row


def cancel(db, scope, actor, run_id, now):
    row = db.execute("SELECT * FROM runs WHERE s=? AND id=? AND actor=? AND event IS NOT NULL "
                     "AND state IN ('queued','running')", (scope.key, run_id, actor)).fetchone()
    if not row:
        # An unsent report can be withdrawn. A committed schedule needs an explicit change.
        changed = db.execute(
            "UPDATE outbox SET state='cancelled' WHERE s=? AND run=? AND state IN ('pending','leased') "
            "AND EXISTS (SELECT 1 FROM runs r WHERE r.s=outbox.s AND r.id=outbox.run AND r.actor=? "
            "AND r.event IS NOT NULL AND r.report_id IS NOT NULL AND r.state='committed')",
            (scope.key, run_id, actor),
        ).rowcount
        if changed:
            trace(db, scope.key, run_id, "delivery", "cancelled", now)
        return bool(changed)
    finish_run(db, row, "cancelled", "user_cancelled", now)
    return True
