"""Consent, scoped WAV tickets and the daily speech budget. Raw audio is transient."""
from __future__ import annotations

from hashlib import sha256

from ..contracts import Rejected, identifier, identity
from ..persistence.storage import capabilities, policy, trace, valid
from ..policy import features
from ..scheduling.calendar import window
from . import audio

WAIT_MS = 35_000
DEFAULTS = {"input_enabled": False, "output_enabled": False, "transcribe_all": False, "max_duration": 30,
                "daily_asr": 100, "daily_tts": 50}


def available(service, direction):
    method = "transcribe" if direction == "input" else "synthesize"
    return callable(getattr(service, method, None))


def settings(db, s):
    row = db.execute("SELECT * FROM voice_settings WHERE s=?", (s,)).fetchone()
    return {k: row[k] for k in DEFAULTS} if row else dict(DEFAULTS)


def enabled(db, s, direction):
    return settings(db, s)[direction + "_enabled"] and features.allowed(db, s, "voice_" + direction)


def configure(db, s, *, input_enabled, output_enabled, transcribe_all=False, max_duration=30,
              daily_asr=100, daily_tts=50):
    room = policy(db, s)
    if (any(type(v) is not bool for v in (input_enabled, output_enabled, transcribe_all))
            or transcribe_all and (room["kind"] != "group" or not input_enabled)
            or type(max_duration) is not int or not 1 <= max_duration <= audio.MAX_SECONDS
            or any(type(n) is not int or not 1 <= n <= 10000 for n in (daily_asr, daily_tts))):
        raise Rejected("invalid_voice_settings")
    values = (input_enabled, output_enabled, transcribe_all, max_duration, daily_asr, daily_tts)
    if values == tuple(settings(db, s).values()):
        return
    db.execute("INSERT OR REPLACE INTO voice_settings VALUES(?,?,?,?,?,?,?)", (s, *values))
    db.execute("UPDATE scopes SET policy=policy+1 WHERE s=?", (s,))
    db.execute("DELETE FROM voice_sources WHERE s=? AND (state!='done' OR ?=0)", (s, input_enabled))


def usage(db, s, now):
    policy(db, s)
    day, _ = window("today", now)
    used = db.execute("SELECT kind,count(*) FROM voice_calls WHERE s=? AND at>=? GROUP BY kind", (s, day))
    return {**settings(db, s), "used_asr": 0, "used_tts": 0, **{"used_"+r[0]: r[1] for r in used}}


def reserve(db, run, kind, now):
    s, rid = run["s"], run["id"]
    config = usage(db, s, now)
    if config["used_"+kind] >= config["daily_"+kind]:
        raise Rejected("speech_limit")
    if not db.execute("INSERT OR IGNORE INTO voice_calls VALUES(?,?,?,?,'started')", (s, rid, kind, now)).rowcount:
        raise Rejected("speech_uncertain")
    trace(db, s, rid, kind, "started", now)


def complete(db, run, kind, state, now):
    db.execute("UPDATE voice_calls SET state=? WHERE s=? AND run=? AND kind=?", (state, run["s"], run["id"], kind))
    trace(db, run["s"], run["id"], kind, state, now)


def quoted(db, run, ref):
    s, actor = run["s"], run["actor"]
    if not ref or not enabled(db, s, "input"):
        return None
    source = db.execute(
        "SELECT key,actor FROM events WHERE s=? AND key=? AND seq<=? AND kind='voice' AND NOT excluded "
        "AND actor!=(SELECT account FROM scopes WHERE s=?)", (s, ref, run["through_seq"], s),
    ).fetchone()
    if source and (source["actor"] == actor or {"history.read", "voice.transcribe"} <= capabilities(db, s, actor)):
        return source["key"]
    return None


def request(db, s, rid, event, mode, now):
    until = now+WAIT_MS
    if not db.execute("INSERT OR IGNORE INTO voice_requests VALUES(?,?,?,?,?)",
                      (s, rid, event, mode, until)).rowcount:
        return
    db.execute(
        "INSERT INTO voice_sources(s,event,ticket,expires,state) VALUES(?,?,?,?,'pending') "
        "ON CONFLICT(s,event) DO UPDATE SET ticket=excluded.ticket,expires=excluded.expires,state='pending',"
        "sha='',wav=NULL WHERE voice_sources.state IN ('pending','ready','unavailable') AND voice_sources.expires<=?",
        (s, event, identity(), until, now),
    )


def expire(db, s, now):
    db.execute("DELETE FROM voice_sources WHERE s=? AND state IN ('pending','ready','unavailable','failed','processing') "
               "AND expires<=?", (s, now))


def wake(db, s, event, now):
    db.execute("UPDATE runs SET ready=? WHERE s=? AND state='queued' AND reason='waiting_voice' AND id IN "
               "(SELECT run FROM voice_requests WHERE s=? AND event=?)", (now, s, s, event))


def _authorized(db, s, event, now):
    rows = db.execute(
        "SELECT r.* FROM runs r JOIN voice_requests v ON r.s=v.s AND r.id=v.run "
        "WHERE r.s=? AND v.event=? AND v.until_ms>? AND r.deadline>? AND r.state IN ('queued','running')",
        (s, event, now, now),
    )
    return any(valid(db, row) for row in rows)


class Inbox:
    def __init__(self, store, clock, active):
        self.store, self.clock, self.active = store, clock, active

    def pending(self, scope):
        s, now = scope.key, self.clock()
        with self.store.read() as db:
            policy(db, s)
            if not self.active() or not enabled(db, s, "input"):
                return []
            rows = db.execute(
                "SELECT v.event,e.actor,v.ticket FROM voice_sources v JOIN events e ON v.s=e.s AND v.event=e.key "
                "WHERE v.s=? AND v.state='pending' AND v.expires>? AND NOT e.excluded ORDER BY v.expires,e.seq",
                (s, now),
            )
            result = []
            for row in rows:
                if _authorized(db, s, row["event"], now):
                    result.append(dict(row))
                    if len(result) >= 8:
                        break
            return result

    def upload(self, scope, ticket, raw, checksum, *, guard=None):
        if not isinstance(raw, bytes) or len(raw) > audio.MAX_WAV or sha256(raw).hexdigest() != checksum:
            raise Rejected("invalid_audio")
        return self._settle(scope, ticket, audio.normalize(raw), checksum, guard)

    def unavailable(self, scope, ticket, *, guard=None):
        return self._settle(scope, ticket, None, "", guard)

    def _settle(self, scope, ticket, data, sha, guard):
        s = scope.key
        with self.store.write() as db:
            now = self.clock()
            policy(db, s)
            if guard:
                guard(db, now)
            row = db.execute("SELECT event,state,sha,expires FROM voice_sources WHERE s=? AND ticket=?",
                             (s, identifier(ticket))).fetchone()
            if not row or not self.active() or row["expires"] <= now or not enabled(db, s, "input"):
                raise Rejected("invalid_ticket")
            if row["state"] != "pending":
                if data and row["sha"] != sha:
                    raise Rejected("media_conflict")
                return "ready" if row["sha"] else "unavailable"
            if not _authorized(db, s, row["event"], now):
                raise Rejected("invalid_ticket")
            if data and len(data) > 44 + settings(db, s)["max_duration"] * audio.RATE * 2:
                raise Rejected("invalid_audio")
            state = "ready" if data else "unavailable"
            db.execute("UPDATE voice_sources SET state=?,wav=?,sha=? WHERE s=? AND ticket=?",
                       (state, data, sha, s, ticket))
            wake(db, s, row["event"], now)
            return state
