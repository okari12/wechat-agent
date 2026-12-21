"""Scope and member access. Caller owns the transaction, including first-time setup."""
from __future__ import annotations

from ..contracts import Rejected, Scope, identifier
from ..knowledge import sharing
from ..media import video, voice
from ..persistence.storage import grant_version, overrides, policy
from ..scheduling import policy as schedule_policy
from ..web import sources as share_sources
from .features import CAPABILITIES, INHERITED


def configure(db, scope: Scope, *, enabled: bool):
    if type(enabled) is not bool:
        raise Rejected("invalid_policy")
    db.execute("INSERT INTO scopes(s,account,kind,peer,enabled) VALUES(?,?,?,?,?) "
               "ON CONFLICT(s) DO UPDATE SET enabled=excluded.enabled,policy=policy+1 "
               "WHERE enabled!=excluded.enabled",
               (scope.key, scope.account, scope.kind, scope.peer, int(enabled)))
    if not enabled:
        sharing.disable(db, scope.key)
        db.execute("DELETE FROM group_options WHERE s=?", (scope.key,))
        db.execute("DELETE FROM voice_sources WHERE s=?", (scope.key,))
        db.execute("DELETE FROM voice_settings WHERE s=?", (scope.key,))
        db.execute("DELETE FROM video_settings WHERE s=?", (scope.key,))
        db.execute("DELETE FROM participation WHERE s=?", (scope.key,))
        db.execute("DELETE FROM open_mentions WHERE s=?", (scope.key,))
        db.execute("DELETE FROM mention_candidates WHERE s=?", (scope.key,))
        db.execute("UPDATE share_settings SET enabled=0,auto=0,browser=0,search=0 WHERE s=?", (scope.key,))
        db.execute("DELETE FROM share_cache WHERE s=?", (scope.key,))
        db.execute("UPDATE media_policy SET enabled=0,generation=generation+1,indexing='off' WHERE s=?", (scope.key,))
        db.execute("UPDATE media SET state='disabled' WHERE s=? AND state='pending'", (scope.key,))
        db.execute("DELETE FROM media_wait WHERE s=?", (scope.key,))
        db.execute("DELETE FROM media_vectors WHERE s=?", (scope.key,))
        db.execute("DELETE FROM media_gaps WHERE s=?", (scope.key,))
        db.execute("DELETE FROM adapter_sessions WHERE s=?", (scope.key,))
        db.execute("UPDATE jobs SET state='paused',revision=revision+1 WHERE s=? AND state='active'",
                   (scope.key,))
        db.execute("UPDATE runs SET state='cancelled',reason='disabled' WHERE s=? "
                   "AND state IN ('running','queued')", (scope.key,))
        db.execute("UPDATE outbox SET state='cancelled' WHERE s=? AND state IN ('pending','leased')",
                   (scope.key,))


def grant(db, scope, actor, caps, *, denied=None):
    """Replace explicit grants. Only an explicit denial list can clear an existing denial."""
    identifier(actor)
    if (not isinstance(caps, set) or caps - CAPABILITIES
            or denied is not None and (not isinstance(denied, set) or denied - CAPABILITIES)):
        raise Rejected("invalid_grants")
    s = scope.key
    room = policy(db, s)
    if actor in (room["account"], "notify@all") or scope.kind == "dm" and actor != scope.peer:
        raise Rejected("invalid_grants")
    old, blocked = overrides(db, s, actor)
    denied = blocked if denied is None else denied
    if (old, blocked) == (caps, denied) and grant_version(db, s, actor):
        return False
    db.execute("DELETE FROM grants WHERE s=? AND actor=?", (s, actor))
    db.executemany("INSERT INTO grants VALUES(?,?,?)", ((s, actor, cap) for cap in caps))
    if denied != blocked:
        db.execute("DELETE FROM member_denials WHERE s=? AND actor=?", (s, actor))
        db.executemany("INSERT INTO member_denials VALUES(?,?,?)", ((s, actor, cap) for cap in denied))
    db.execute("INSERT INTO members VALUES(?,?,1) ON CONFLICT(s,actor) "
               "DO UPDATE SET revision=revision+1", (s, actor))
    schedule_policy.reconcile(db, s, actor)
    return True


def bind_local(store, scope, member, *, vision=False, web=False, auto=False, search=False, browser=False,
               voice_input=False, voice_output=False, charts=False, share_media=False, sandbox=False,
               illustrations=False, grounded_memory=False, files=False):
    """Only a new single-scope rehearsal store receives the initial grant."""
    identifier(member)
    with store.write() as db:
        if db.execute("SELECT 1 FROM directory_host").fetchone():
            raise Rejected("scope_or_owner_mismatch")
        existing = db.execute("SELECT s,enabled FROM scopes").fetchall()
        if existing:
            if (len(existing) != 1 or existing[0]["s"] != scope.key or not existing[0]["enabled"]
                    or not db.execute("SELECT 1 FROM members WHERE s=? AND actor=?",
                                      (scope.key, member)).fetchone()):
                raise Rejected("scope_or_owner_mismatch")
            return
        configure(db, scope, enabled=True)
        grants = {"schedule.repeat"}
        if scope.kind == "group":
            grants.update(("history.read", "schedule.report"))
        if charts:
            grants.add("charts.draw")
        if grounded_memory:
            db.execute("INSERT INTO features VALUES(?, 'grounded_memory', 1)", (scope.key,))
        if illustrations:
            grants.add("images.create")
            db.execute("INSERT INTO features VALUES(?, 'illustrations', 1)", (scope.key,))
        if files and scope.kind == "group":
            grants.update(("files.read", "files.send"))
            db.execute("INSERT INTO features VALUES(?, 'files', 1)", (scope.key,))
        if sandbox:
            grants.add("sandbox.run")
            db.execute("INSERT INTO features VALUES(?, 'sandbox', 1)", (scope.key,))
        if voice_input or voice_output:
            voice.configure(db, scope.key, input_enabled=voice_input, output_enabled=voice_output)
            if voice_input and scope.kind == "group":
                grants.add("voice.transcribe")
        if vision:
            db.execute("INSERT INTO media_policy VALUES(?,1,'off',1)", (scope.key,))
            grants.add("media.read")
        if share_media:
            if not web or not vision:
                raise Rejected("invalid_video_settings")
            video.configure(db, scope.key, enabled=True)
            grants.add("links.media")
        if web or auto or search or browser:
            share_sources.configure(db, scope.key, enabled=web, auto=auto, search=search, browser=browser)
            grants.add("links.read")
            if browser and scope.kind == "group":
                grants.add("links.render")
            if search:
                grants.add("web.search")
        grant(db, scope, member, grants - INHERITED if scope.kind == "group" else grants)
