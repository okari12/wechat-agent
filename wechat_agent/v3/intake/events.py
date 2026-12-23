"""Durable message routing and the trusted API for presenting user revisions."""

from __future__ import annotations

import re
from itertools import islice

from ..activity import diagnostics, lookup
from ..context import material, scene
from ..context.history import classify
from ..contracts import Message, Rejected, Scope, Withdrawal, identity
from ..delivery.outbox import enqueue
from ..documents import library as file_library
from ..knowledge import aliases
from ..media import clips, voice
from ..media import library as media
from ..persistence.runtime import (
    _RESUMABLE,
    _WAIT_SQL,
    NATIVE_MS,
    RUN_LIMIT,
    TURN_MS,
    cancel,
    finish_run,
    inputs,
    revise,
    status,
)
from ..persistence.storage import capabilities, grant_version, policy, trace, valid
from ..scheduling import watches
from ..web import sources as share_sources
from . import burst, interrupts, participation, revision


def _active(db, scope, msg, now):
    """Only an explicit quote may select one of several same-actor active tasks."""
    s = scope["s"]
    rows = db.execute(
        "SELECT r.*,n.started,n.connection,w.phase FROM runs r LEFT JOIN read_runs n "
        "ON n.s=r.s AND n.run=r.id LEFT JOIN task_work w ON w.s=r.s AND w.run=r.id "
        "WHERE r.s=? AND r.actor=? AND (r.state='running' OR "
        f"(r.state='queued' AND r.reason IN {_WAIT_SQL})) "
        "AND r.job IS NULL "
        "AND (?='' OR r.event=?) AND r.deadline>? AND r.policy=? AND r.memory=? AND r.access=? "
        "ORDER BY r.rowid DESC",
        (
            s,
            msg.actor,
            *_RESUMABLE,
            msg.reply_to,
            msg.reply_to,
            now,
            scope["policy"],
            scope["memory"],
            grant_version(db, s, msg.actor),
        ),
    ).fetchall()
    return [row for row in rows if interrupts.interruptible(row)]


def _directed_edit(db, scope, msg, now, profile):
    if scope["kind"] != "group" or not revision.candidate(msg):
        return None
    parents = _active(db, scope, msg, now)
    if len(parents) != 1:
        return None
    parent = parents[0]
    if (
        not parent["request_key"].startswith(("event:", "voice:"))
        or interrupts.awaiting_transcript(db, parent)
        or parent["anchor"] > msg.at
        or parent["connection"] != profile.key
        or parent["started"] is None
        or (parent["phase"] not in ("held", "waiting") and parent["started"] <= now - NATIVE_MS)
        or parent["attempts"] >= RUN_LIMIT
        or parent["revision"] >= RUN_LIMIT
        or not valid(db, parent)
    ):
        return None
    if db.execute(
        "SELECT 1 FROM run_links WHERE s=? AND parent=? AND kind='candidate'", (parent["s"], parent["id"])
    ).fetchone():
        return None
    return parent if revision.applies(inputs(db, parent), msg) else None


def _link_candidate(db, scope, msg, rid, now):
    """The link also fences the child from ordinary claims until the parent checks it."""
    s = scope["s"]
    parents = _active(db, scope, msg, now)
    if len(parents) == 1:
        parent = parents[0]["id"]
        db.execute("INSERT INTO run_links(s,child,parent,kind) VALUES(?,?,?,'candidate')", (s, rid, parent))
        if msg.reply_to:
            interrupts.release_hold(db, s, parent)
    elif len(parents) > 1 and re.search(r"停一下|停止|别发|不要发|别做|先别|取消|撤回|算了", msg.text):
        interrupts.hold(db, s, rid, parents, now)
        return True
    return False


def _accept(
    db,
    s,
    message: Message,
    now,
    backfill,
    *,
    amendment=False,
    allow_auto=False,
    fast=False,
    public_ports=None,
    quiet=0,
    native_read=None,
    heavy_ms=TURN_MS,
    resolve_reply=None,
    capture_request=None,
):
    checksum = message.checksum()
    prior = db.execute("SELECT digest FROM events WHERE s=? AND key=?", (s, message.key)).fetchone()
    if prior:
        if prior["digest"] != checksum:
            raise Rejected("source_conflict")
        row = db.execute(
            "SELECT id FROM runs WHERE s=? AND event=? AND request_key NOT LIKE 'progress:%' "
            "UNION ALL SELECT run FROM amendments WHERE s=? AND event=? "
            "UNION ALL SELECT run FROM fragments WHERE s=? AND event=?",
            (s, message.key, s, message.key, s, message.key),
        ).fetchone()
        return row["id"] if row else None
    scope = policy(db, s)
    fresh = not backfill and now - TURN_MS < message.at <= now + 60_000 and message.actor != scope["account"]
    spoken = message.kind == "voice" and fresh and not amendment and voice.enabled(db, s, "input")
    role = (scope["kind"] == "group" and message.kind == "text" and not message.link
            and not message.reply_to and not amendment and message.text.strip().split()[:1] == ["/人设"])
    bare = message.kind == "text" and message.addressed and not message.text.strip()
    request = (spoken or message.kind == "text" and (bool(message.text.strip()) or bare and bool(message.reply_to))) and (
        role or message.addressed or scope["kind"] == "dm"
    )
    accepted = request and fresh
    # Unreviewed native captions must not enter the ordinary quote, report or memory path.
    body = {"voice": "[语音]", "video": "[视频]"}.get(message.kind, "[分享卡片]" if message.link else message.text)
    # Native backfills can label our own sent text as ordinary chat.
    kind = "bot" if message.actor == scope["account"] else message.kind
    category, characters = classify(
        kind, "" if message.kind == "voice" and not message.text.strip() else body
    )
    cursor = db.execute(
        "INSERT INTO events(s,key,digest,actor,author,body,at,received,kind,origin,reply_to,request,"
        "category,characters) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            s,
            message.key,
            checksum,
            message.actor,
            message.author,
            body,
            message.at,
            now,
            message.kind,
            "history" if backfill else "live",
            message.reply_to,
            int(request),
            category,
            characters,
        ),
    )
    if not backfill and scope["kind"] == "group" and kind not in ("bot", "system"):
        aliases.observe(db, s, message, cursor.lastrowid)
    # Remember the real event, but never start or amend an interaction for a muted actor.
    if fresh and "chat.reply" not in capabilities(db, s, message.actor):
        if amendment:
            raise Rejected("access_changed")
        return None
    bound = directed = None
    # A punctuation fragment belongs to an unstarted request. Later questions get a normal turn.
    question = fresh and not amendment and message.kind == "text" and burst.question(message.text)
    if (
        question
        and quiet
        and not message.reply_to
        and (merged := burst.merge(db, scope, message, cursor.lastrowid, now, quiet))
    ):
        burst.remember_candidate(db, scope, message, now, handled=True)
        return merged
    if native_read and fresh and not amendment and scope["kind"] == "group" and message.kind == "text":
        directed = interrupts.control(db, scope, message, now)
    # Scope/TTL only determine whether to wake up without an @. No diagnostic bypass.
    follow = question and diagnostics._recent(
        db, s, message.actor, cursor.lastrowid - 1, now, quote=message.reply_to,
        exceptional=not message.reply_to, automatic=True, explain=True,
    )
    if (follow and not (accepted or message.reply_to) and follow[1]["delivery"]["state"] == "confirmed"
            and not lookup.uninterrupted(db, follow[0], cursor.lastrowid - 1, now, window=lookup.ISSUE_MS)):
        follow = None
    if not (follow or directed) and fresh and not amendment and native_read and native_read.actions and resolve_reply:
        directed = resolve_reply(db, scope, message, now)
    clip = None
    if (fresh and native_read and native_read.image_in and message.kind == "text"
            and not (amendment or follow or directed or question or material.declined(message.text))):
        clip = clips.source(db, scope, message, cursor.lastrowid - 1)
    if follow or directed or clip:
        request = accepted = True
        db.execute("UPDATE events SET request=1 WHERE s=? AND key=?", (s, message.key))
    elif fresh and not amendment and not role:
        if native_read and (parent := _directed_edit(db, scope, message, now, native_read)):
            db.execute("UPDATE events SET request=1 WHERE s=? AND key=?", (s, message.key))
            burst.remember_candidate(db, scope, message, now, handled=True)
            revise(db, parent, message.key, now)
            return parent["id"]
        bound = burst.preceding(db, scope, message, now)
        if bound and not participation.yield_to_mention(db, s, bound["key"], now):
            burst.remember_candidate(db, scope, message, now, handled=True)
            return None
        if bound or bare and not message.reply_to or (burst.take_address(db, scope, message, now) and (message.kind == "text" or spoken)):
            request = accepted = True
            db.execute("UPDATE events SET request=1 WHERE s=? AND key=?", (s, message.key))
        if merged := burst.merge(db, scope, message, cursor.lastrowid, now, quiet):
            burst.remember_candidate(db, scope, message, now, handled=True)
            return merged
    continuing = (
        not accepted
        and fresh
        and not amendment
        and burst.follow_up(db, scope, message, cursor.lastrowid, now)
    )
    if continuing:
        request = accepted = True
        db.execute("UPDATE events SET request=1 WHERE s=? AND key=?", (s, message.key))
    can_auto = share_sources.register(db, s, message, ports=public_ports)
    # Only a single own live task may receive a soft control. Ordinary chatter stays unaddressed.
    probe = (fast and fresh and not (accepted or amendment or can_auto or message.link or message.files)
             and scope["kind"] == "group" and burst.short(message) and not burst.directed_elsewhere(message)
             and "@" not in message.text and "＠" not in message.text and len(_active(db, scope, message, now)) == 1)
    auto = (bool(native_read) and allow_auto and can_auto and fresh and not (request or amendment or message.reply_to)
            and (message.kind == "card" or not burst.directed_elsewhere(message)))
    if fresh:
        media.register(db, s, message, now)
        if message.files:
            file_library.register(db, s, message, now)
    if amendment and not accepted:
        raise Rejected("invalid_amendment")
    mode = ""
    watched = False
    if fresh and scope["kind"] == "group" and not (accepted or amendment or probe):
        watched = watches.observe(db, scope, message, category, cursor.lastrowid, now)
        if not auto and not watched:
            mode = participation.choose(db, s, message, cursor.lastrowid, now)
    ambient = bool(spoken and not accepted and voice.settings(db, s)["transcribe_all"])
    if fresh:
        burst.remember_candidate(
            db, scope, message, now, handled=accepted or amendment or auto or ambient or watched
        )
    if amendment or not (accepted or auto or mode or ambient or probe):
        return None
    run = identity()
    prefix = "join:" if mode else "auto-share:" if auto else "event:"
    if probe:
        prefix = "probe:"
    if role:
        prefix = "persona:"
    if continuing:
        prefix = "follow:"
    if spoken:
        prefix = "ambient:" if ambient else "voice:"
    if isinstance(directed, interrupts.Control):
        prefix = "control:"
    wait = (min(burst.HARD_MS, max(quiet, 2000)) if bare and not bound and not message.reply_to and quiet
            else quiet if accepted and not (role or follow or directed) and (bound or burst.short(message)) else 0)
    db.execute(
        "INSERT INTO runs(s,id,request_key,actor,event,anchor,through_seq,policy,memory,access,state,ready,deadline)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,'queued',?,?)",
        (
            s,
            run,
            prefix + message.key,
            message.actor,
            message.key,
            now,
            cursor.lastrowid - 1,
            scope["policy"],
            scope["memory"],
            grant_version(db, s, message.actor),
            now + wait,
            now + TURN_MS,
        ),
    )
    if question:
        trace(db, s, run, "view", "activity", now)
        if follow:
            row, _, expires, public = follow
            db.execute("INSERT INTO diagnostic_refs VALUES(?,?,?,?,?,?)",
                       (s, run, row["id"], row["revision"], expires, int(public)))
    elif isinstance(directed, interrupts.Control):
        directed.apply(db, scope, run, now)
        return run
    elif isinstance(directed, Withdrawal):
        parent = db.execute(
            "SELECT * FROM runs WHERE s=? AND id=? AND actor=? "
            "AND job IS NULL AND state IN ('running','queued')",
            (s, directed.parent, message.actor),
        ).fetchone()
        if not parent:
            raise Rejected("stale_run")
        finish_run(db, parent, "cancelled", "user_cancelled", now)
        db.execute(
            "INSERT INTO run_links(s,child,parent,kind) VALUES(?,?,?,'cancel')", (s, run, parent["id"])
        )
        enqueue(db, s, run, now, directed.text)
        finish_run(db, {"s": s, "id": run}, "committed", "cancel", now)
        return run
    elif directed:
        directed(db, run)
    elif bound:
        db.execute("INSERT INTO bound_inputs VALUES(?,?,?,?)", (s, run, bound["key"], bound["kind"]))
        if bound["kind"] == "image":
            media.renew_photo(db, s, bound["key"], run, now)
    elif clip:
        clips.request(db, s, run, clip, now)
    elif spoken:
        voice.request(db, s, run, message.key, "ambient" if ambient else "direct", now)
    elif (accepted or probe) and not role and _link_candidate(db, scope, message, run, now):
        trace(db, s, run, "input", "ambiguous_target", now)
        return run
    if native_read and prefix in ("event:", "follow:", "voice:", "auto-share:"):
        db.execute("INSERT INTO read_runs(s,run,connection,lane) VALUES(?,?,?,?)",
                   (s, run, native_read.key, "share" if auto else "chat"))
        db.execute("INSERT INTO task_work(s,run,cutoff,quiet) VALUES(?,?,?,1)", (s, run, now + heavy_ms))
    if mode:
        db.execute("INSERT INTO participation_runs VALUES(?,?,?,?)", (s, run, mode, now))
        trace(db, s, run, "admission", mode, now)
    if wait:
        db.execute("UPDATE runs SET reason='collecting' WHERE s=? AND id=?", (s, run))
    trace(db, s, run, "input", "auto_share" if auto else "received", now)
    if capture_request and prefix == "event:" and native_read and native_read.actions and not bound:
        capture_request(db, s, run, message, now)
    return run


class Intake:
    def __init__(self, store, clock, *, merge_ms=burst.QUIET_MS, resolve_reply=None, capture_request=None):
        if type(merge_ms) is not int or not 0 <= merge_ms <= burst.HARD_MS:
            raise ValueError("invalid_merge_ms")
        self.merge_ms = merge_ms
        self.resolve_reply = resolve_reply
        self.capture_request = capture_request
        self.store = store
        self.clock = clock

    def receive(self, scope: Scope, message: Message, *, guard=None):
        with self.store.write() as db:
            now = self.clock()
            if guard:
                guard(db, now)
            web = getattr(self, "web", None)
            return _accept(
                db,
                scope.key,
                message,
                now,
                False,
                allow_auto=web is not None,
                fast=getattr(self, "fast_provider", None) is not None,
                public_ports=getattr(web, "ports", None),
                quiet=self.merge_ms,
                native_read=getattr(self, "native_read", None),
                heavy_ms=getattr(getattr(self, "budget", None), "heavy_ms", TURN_MS),
                resolve_reply=self.resolve_reply,
                capture_request=self.capture_request,
            )

    def amend(self, scope, run_id, revision, message: Message):
        """Bind an explicit same-author correction without resetting the deadline or call budget."""
        if type(revision) is not int or revision < 1:
            raise Rejected("stale_run")
        s = scope.key
        with self.store.write() as db:
            now = self.clock()
            previous = db.execute(
                "SELECT a.run,a.revision,e.digest FROM amendments a JOIN events e ON e.s=a.s AND e.key=a.event "
                "WHERE a.s=? AND a.event=?",
                (s, message.key),
            ).fetchone()
            if previous:
                if (
                    previous["run"] != run_id
                    or previous["revision"] != revision + 1
                    or previous["digest"] != message.checksum()
                ):
                    raise Rejected("source_conflict")
                return previous["revision"]
            run = db.execute(
                "SELECT * FROM runs WHERE s=? AND id=? AND actor=? AND revision=? AND job IS NULL "
                "AND state IN ('queued','running') AND attempts<? AND deadline>?",
                (s, run_id, message.actor, revision, RUN_LIMIT, now),
            ).fetchone()
            if (
                not run
                or revision >= RUN_LIMIT
                or share_sources.automatic(run)
                or scene.candidate(run)
                or run["request_key"].startswith("ambient:")
                or not valid(db, run)
            ):
                raise Rejected("stale_run")
            if db.execute("SELECT 1 FROM events WHERE s=? AND key=?", (s, message.key)).fetchone():
                raise Rejected("source_conflict")
            _accept(db, s, message, now, False, amendment=True)
            revise(db, run, message.key, now)
            return revision + 1

    def status(self, scope, actor, run_id):
        with self.store.read() as db:
            return status(db, scope, actor, run_id)

    def cancel(self, scope, actor, run_id):
        """Cancel work and unsent reply parts. Changing a schedule is a separate command."""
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
