"""A single V3 file. Never migrate or open a V2 database as the V3 store."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import sqlite3
import threading

from .contracts import Rejected
from .hooks import require_host

_SCHEMA = """
CREATE TABLE IF NOT EXISTS scopes(
 s TEXT PRIMARY KEY, account TEXT NOT NULL, kind TEXT NOT NULL, peer TEXT NOT NULL,
 enabled INTEGER NOT NULL, policy INTEGER NOT NULL DEFAULT 1, memory INTEGER NOT NULL DEFAULT 1,
 UNIQUE(account,kind,peer)
);
CREATE TABLE IF NOT EXISTS directory_host(
 id INTEGER PRIMARY KEY CHECK(id=1), account TEXT NOT NULL, device TEXT NOT NULL,
 instance TEXT, seen INTEGER, checksum TEXT
);
CREATE TABLE IF NOT EXISTS directory_rooms(
 s TEXT PRIMARY KEY REFERENCES scopes, binding TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
 present INTEGER NOT NULL, generation TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS directory_activation AFTER UPDATE OF enabled ON scopes
 WHEN OLD.enabled!=NEW.enabled BEGIN
 UPDATE directory_rooms SET generation=lower(hex(randomblob(16))) WHERE s=NEW.s;
END;
CREATE TABLE IF NOT EXISTS members(
 s TEXT NOT NULL REFERENCES scopes, actor TEXT NOT NULL, revision INTEGER NOT NULL,
 PRIMARY KEY(s,actor)
);
CREATE TABLE IF NOT EXISTS grants(
 s TEXT NOT NULL REFERENCES scopes, actor TEXT NOT NULL, capability TEXT NOT NULL,
 PRIMARY KEY(s,actor,capability)
);
CREATE TABLE IF NOT EXISTS events(
 seq INTEGER PRIMARY KEY AUTOINCREMENT, s TEXT NOT NULL REFERENCES scopes, key TEXT NOT NULL,
 digest TEXT NOT NULL, actor TEXT NOT NULL, author TEXT NOT NULL, body TEXT NOT NULL,
 at INTEGER NOT NULL, received INTEGER NOT NULL, kind TEXT NOT NULL, origin TEXT NOT NULL,
 reply_to TEXT NOT NULL, request INTEGER NOT NULL, excluded INTEGER NOT NULL DEFAULT 0,
 category TEXT NOT NULL, characters INTEGER NOT NULL,
 UNIQUE(s,key)
);
CREATE INDEX IF NOT EXISTS event_names ON events(s,author,seq);
CREATE INDEX IF NOT EXISTS event_member ON events(s,actor,at,seq);
CREATE INDEX IF NOT EXISTS replies ON events(s,reply_to,seq) WHERE reply_to!='';
CREATE INDEX IF NOT EXISTS live_sequence ON events(s,seq) WHERE origin='live';
CREATE TABLE IF NOT EXISTS open_mentions(
 s TEXT NOT NULL, actor TEXT NOT NULL, event TEXT NOT NULL, at INTEGER NOT NULL,
 expires INTEGER NOT NULL, policy INTEGER NOT NULL, access INTEGER NOT NULL,
 PRIMARY KEY(s,actor), FOREIGN KEY(s,event) REFERENCES events(s,key)
);
CREATE TABLE IF NOT EXISTS share_settings(
 s TEXT PRIMARY KEY REFERENCES scopes, enabled INTEGER NOT NULL, auto INTEGER NOT NULL,
 browser INTEGER NOT NULL, search INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS share_sources(
 s TEXT NOT NULL, event TEXT NOT NULL, ordinal INTEGER NOT NULL, url TEXT NOT NULL,
 title TEXT NOT NULL, description TEXT NOT NULL,
 PRIMARY KEY(s,event,ordinal), FOREIGN KEY(s,event) REFERENCES events(s,key)
);
CREATE INDEX IF NOT EXISTS recent_shares ON events(s,at,seq) WHERE NOT excluded AND category='shares';
CREATE TABLE IF NOT EXISTS share_cache(
 s TEXT NOT NULL, cache_key TEXT NOT NULL, event TEXT NOT NULL, ordinal INTEGER NOT NULL, url TEXT NOT NULL,
 title TEXT NOT NULL, body TEXT NOT NULL, channel TEXT NOT NULL, created INTEGER NOT NULL, expires INTEGER NOT NULL,
 PRIMARY KEY(s,cache_key), FOREIGN KEY(s,event,ordinal) REFERENCES share_sources(s,event,ordinal)
);
CREATE INDEX IF NOT EXISTS share_until ON share_cache(s,expires);
CREATE TABLE IF NOT EXISTS share_payloads(
 s TEXT NOT NULL, cache_key TEXT NOT NULL, part INTEGER NOT NULL, kind TEXT NOT NULL,
 asset TEXT NOT NULL, preview TEXT NOT NULL, coverage TEXT NOT NULL, PRIMARY KEY(s,cache_key,part),
 FOREIGN KEY(s,cache_key) REFERENCES share_cache(s,cache_key) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS video_settings(
 s TEXT PRIMARY KEY REFERENCES scopes, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_policy(
 s TEXT PRIMARY KEY REFERENCES scopes, enabled INTEGER NOT NULL, indexing TEXT NOT NULL, generation INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS media(
 s TEXT NOT NULL, event TEXT NOT NULL, ordinal INTEGER NOT NULL, part TEXT NOT NULL,
 ticket TEXT NOT NULL, expires INTEGER NOT NULL, state TEXT NOT NULL, sha TEXT NOT NULL DEFAULT '',
 generation INTEGER NOT NULL, incomplete INTEGER NOT NULL, PRIMARY KEY(s,event,ordinal), UNIQUE(s,ticket),
 FOREIGN KEY(s,event) REFERENCES events(s,key)
);
CREATE INDEX IF NOT EXISTS media_hash ON media(s,sha);
CREATE TABLE IF NOT EXISTS media_files(
 s TEXT NOT NULL REFERENCES scopes, sha TEXT NOT NULL, size INTEGER NOT NULL, mime TEXT NOT NULL,
 created INTEGER NOT NULL, PRIMARY KEY(s,sha)
);
CREATE TABLE IF NOT EXISTS media_vectors(
 s TEXT NOT NULL, sha TEXT NOT NULL, version TEXT NOT NULL, descriptor BLOB NOT NULL,
 PRIMARY KEY(s,sha,version), FOREIGN KEY(s,sha) REFERENCES media_files(s,sha)
);
CREATE TABLE IF NOT EXISTS image_notes(
 s TEXT NOT NULL, event TEXT NOT NULL, ordinal INTEGER NOT NULL, sha TEXT NOT NULL,
 request TEXT NOT NULL, caption TEXT NOT NULL, created INTEGER NOT NULL,
 PRIMARY KEY(s,event,ordinal), FOREIGN KEY(s,event,ordinal) REFERENCES media(s,event,ordinal),
 FOREIGN KEY(s,request) REFERENCES events(s,key)
);
CREATE INDEX IF NOT EXISTS note_origin ON image_notes(s,request);
CREATE TRIGGER IF NOT EXISTS forget_image_notes AFTER UPDATE OF excluded ON events
 WHEN NEW.excluded=1 BEGIN
 DELETE FROM image_notes WHERE s=NEW.s AND (event=NEW.key OR request=NEW.key);
END;
CREATE TRIGGER IF NOT EXISTS disable_image_notes AFTER UPDATE ON media_policy
 WHEN NEW.enabled=0 OR NEW.indexing='off' BEGIN DELETE FROM image_notes WHERE s=NEW.s; END;
CREATE TABLE IF NOT EXISTS media_gaps(
 s TEXT NOT NULL, sha TEXT NOT NULL, version TEXT NOT NULL,
 PRIMARY KEY(s,sha,version), FOREIGN KEY(s,sha) REFERENCES media_files(s,sha)
);
CREATE TABLE IF NOT EXISTS stickers(
 s TEXT NOT NULL, role_name TEXT NOT NULL, label TEXT NOT NULL, event TEXT NOT NULL, ordinal INTEGER NOT NULL,
 PRIMARY KEY(s,role_name,label), FOREIGN KEY(s,event,ordinal) REFERENCES media(s,event,ordinal)
);
CREATE TABLE IF NOT EXISTS quotes(
 s TEXT NOT NULL, number INTEGER NOT NULL, source TEXT NOT NULL, custom TEXT NOT NULL,
 active INTEGER NOT NULL, PRIMARY KEY(s,number), FOREIGN KEY(s,source) REFERENCES events(s,key)
);
CREATE UNIQUE INDEX IF NOT EXISTS active_quote ON quotes(s,source) WHERE active;
CREATE TABLE IF NOT EXISTS evidence_edges(
 s TEXT NOT NULL, parent TEXT NOT NULL, child TEXT NOT NULL, relation TEXT NOT NULL,
 PRIMARY KEY(s,parent,child), FOREIGN KEY(s,parent) REFERENCES events(s,key),
 FOREIGN KEY(s,child) REFERENCES events(s,key)
);
CREATE INDEX IF NOT EXISTS incoming_edges ON evidence_edges(s,child);
CREATE INDEX IF NOT EXISTS timeline ON events(s,at,seq,actor,category,characters)
 WHERE NOT request AND NOT excluded AND category!='';
CREATE TABLE IF NOT EXISTS jobs(
 s TEXT NOT NULL REFERENCES scopes, id TEXT NOT NULL, owner TEXT NOT NULL,
 rule TEXT NOT NULL, text TEXT NOT NULL, period TEXT NOT NULL, format TEXT NOT NULL,
 next_at INTEGER NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
 state TEXT NOT NULL CHECK(state IN ('active','paused','cancelled')),
 PRIMARY KEY(s,id)
);
CREATE INDEX IF NOT EXISTS upcoming ON jobs(state,next_at);
CREATE INDEX IF NOT EXISTS watching ON jobs(s,state) WHERE next_at=-1;
CREATE TABLE IF NOT EXISTS activity(
 s TEXT PRIMARY KEY REFERENCES scopes, day INTEGER NOT NULL, total INTEGER NOT NULL
);
CREATE TRIGGER IF NOT EXISTS reset_count_after_exclusion AFTER UPDATE OF excluded ON events
 WHEN NEW.excluded!=OLD.excluded BEGIN DELETE FROM activity WHERE s=OLD.s; END;
CREATE TRIGGER IF NOT EXISTS reset_count_after_activation AFTER INSERT ON jobs
 WHEN NEW.next_at=-1 BEGIN DELETE FROM activity WHERE s=NEW.s; END;
CREATE TRIGGER IF NOT EXISTS reset_count_after_resume AFTER UPDATE ON jobs
 WHEN NEW.next_at=-1 BEGIN DELETE FROM activity WHERE s=NEW.s; END;
CREATE TABLE IF NOT EXISTS job_modes(
 s TEXT NOT NULL, job TEXT NOT NULL, focus TEXT NOT NULL, PRIMARY KEY(s,job),
 FOREIGN KEY(s,job) REFERENCES jobs(s,id)
);
CREATE TABLE IF NOT EXISTS schedule_settings(
 s TEXT PRIMARY KEY REFERENCES scopes, per_member INTEGER NOT NULL,
 per_scope INTEGER NOT NULL, min_interval INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS owners ON jobs(s,owner,state);
CREATE TABLE IF NOT EXISTS exceptions(
 s TEXT NOT NULL, job TEXT NOT NULL, occurrence INTEGER NOT NULL, revision INTEGER NOT NULL,
 PRIMARY KEY(s,job,occurrence), FOREIGN KEY(s,job) REFERENCES jobs(s,id)
);
CREATE TABLE IF NOT EXISTS commands(
 s TEXT NOT NULL REFERENCES scopes, actor TEXT NOT NULL, key TEXT NOT NULL,
 digest TEXT NOT NULL, created INTEGER NOT NULL, policy INTEGER NOT NULL,
 access INTEGER NOT NULL, response TEXT NOT NULL, PRIMARY KEY(s,actor,key)
);
CREATE TABLE IF NOT EXISTS runs(
 s TEXT NOT NULL REFERENCES scopes, id TEXT NOT NULL, request_key TEXT NOT NULL,
 actor TEXT NOT NULL, event TEXT, job TEXT, job_rev INTEGER, occurrence INTEGER,
 anchor INTEGER NOT NULL, through_seq INTEGER NOT NULL, policy INTEGER NOT NULL, memory INTEGER NOT NULL, access INTEGER NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('queued','running','committed','failed','cancelled','expired','silent')),
 reason TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0,
 lease TEXT, until_ms INTEGER, ready INTEGER NOT NULL, deadline INTEGER NOT NULL,
 decision TEXT, report_id TEXT, model_calls INTEGER NOT NULL DEFAULT 0, revision INTEGER NOT NULL DEFAULT 1,
 PRIMARY KEY(s,id), UNIQUE(s,request_key), UNIQUE(s,job,occurrence),
 FOREIGN KEY(s,event) REFERENCES events(s,key), FOREIGN KEY(s,job) REFERENCES jobs(s,id),
 CHECK((job IS NULL AND event IS NOT NULL AND occurrence IS NULL AND job_rev IS NULL)
    OR (job IS NOT NULL AND event IS NULL AND occurrence IS NOT NULL AND job_rev IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS voice_settings(
 s TEXT PRIMARY KEY REFERENCES scopes, input_enabled INTEGER NOT NULL, output_enabled INTEGER NOT NULL,
 transcribe_all INTEGER NOT NULL, max_duration INTEGER NOT NULL, daily_asr INTEGER NOT NULL, daily_tts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS voice_sources(
 s TEXT NOT NULL, event TEXT NOT NULL, ticket TEXT NOT NULL, expires INTEGER NOT NULL, state TEXT NOT NULL,
 sha TEXT NOT NULL DEFAULT '', wav BLOB, transcript TEXT NOT NULL DEFAULT '',
 PRIMARY KEY(s,event), UNIQUE(s,ticket), FOREIGN KEY(s,event) REFERENCES events(s,key)
);
CREATE INDEX IF NOT EXISTS voice_pending ON voice_sources(s,state,expires);
CREATE TABLE IF NOT EXISTS voice_requests(
 s TEXT NOT NULL, run TEXT NOT NULL, event TEXT NOT NULL, mode TEXT NOT NULL, until_ms INTEGER NOT NULL,
 PRIMARY KEY(s,run), FOREIGN KEY(s,run) REFERENCES runs(s,id), FOREIGN KEY(s,event) REFERENCES events(s,key)
);
CREATE INDEX IF NOT EXISTS voice_dependents ON voice_requests(s,event);
CREATE TRIGGER IF NOT EXISTS remove_finished_voice_request AFTER UPDATE OF state ON runs
 WHEN NEW.state IN ('failed','cancelled','silent','committed') BEGIN
 DELETE FROM voice_requests WHERE s=NEW.s AND run=NEW.id;
END;
CREATE TRIGGER IF NOT EXISTS purge_unclaimed_voice AFTER DELETE ON voice_requests BEGIN
 DELETE FROM voice_sources WHERE s=OLD.s AND event=OLD.event AND state IN ('pending','ready')
 AND NOT EXISTS(SELECT 1 FROM voice_requests WHERE s=OLD.s AND event=OLD.event);
END;
CREATE TABLE IF NOT EXISTS voice_calls(
 s TEXT NOT NULL, run TEXT NOT NULL, kind TEXT NOT NULL, at INTEGER NOT NULL, state TEXT NOT NULL,
 PRIMARY KEY(s,run,kind), FOREIGN KEY(s,run) REFERENCES runs(s,id)
);
CREATE INDEX IF NOT EXISTS speech_usage ON voice_calls(s,kind,at);
CREATE TRIGGER IF NOT EXISTS purge_excluded_voice AFTER UPDATE OF excluded ON events
 WHEN NEW.excluded=1 BEGIN DELETE FROM voice_sources WHERE s=OLD.s AND event=OLD.key; END;
CREATE TABLE IF NOT EXISTS watch_policy(
 s TEXT PRIMARY KEY REFERENCES scopes, daily_checks INTEGER NOT NULL,
 max_daily INTEGER NOT NULL, cooldown_s INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS watch_batches(
 s TEXT NOT NULL, job TEXT NOT NULL, run TEXT NOT NULL, day INTEGER NOT NULL,
 image INTEGER NOT NULL, notice_at INTEGER, PRIMARY KEY(s,run), FOREIGN KEY(s,run) REFERENCES runs(s,id),
 FOREIGN KEY(s,job) REFERENCES jobs(s,id)
);
CREATE INDEX IF NOT EXISTS watch_budget ON watch_batches(s,day,job,notice_at);
CREATE TABLE IF NOT EXISTS watch_sources(
 s TEXT NOT NULL, job TEXT NOT NULL, event TEXT NOT NULL, run TEXT NOT NULL,
 PRIMARY KEY(s,job,event), FOREIGN KEY(s,event) REFERENCES events(s,key),
 FOREIGN KEY(s,run) REFERENCES watch_batches(s,run)
);
CREATE INDEX IF NOT EXISTS watch_material ON watch_sources(s,run);
CREATE TABLE IF NOT EXISTS job_progress(
 s TEXT NOT NULL, job TEXT NOT NULL, through_seq INTEGER NOT NULL, until_ms INTEGER NOT NULL,
 PRIMARY KEY(s,job), FOREIGN KEY(s,job) REFERENCES jobs(s,id)
);
CREATE TABLE IF NOT EXISTS job_backlog(
 s TEXT NOT NULL, job TEXT NOT NULL, seq INTEGER NOT NULL REFERENCES events(seq),
 PRIMARY KEY(s,job,seq), FOREIGN KEY(s,job) REFERENCES jobs(s,id)
);
CREATE TABLE IF NOT EXISTS job_updates(
 s TEXT NOT NULL, job TEXT NOT NULL, source TEXT NOT NULL, version INTEGER NOT NULL, evidence TEXT NOT NULL,
 status TEXT NOT NULL, run TEXT NOT NULL, PRIMARY KEY(s,job,source,version),
 UNIQUE(s,job,source,evidence), FOREIGN KEY(s,job) REFERENCES jobs(s,id),
 FOREIGN KEY(s,source) REFERENCES events(s,key), FOREIGN KEY(s,evidence) REFERENCES events(s,key),
 FOREIGN KEY(s,run) REFERENCES runs(s,id)
);
CREATE INDEX IF NOT EXISTS runnable ON runs(state,ready);
CREATE INDEX IF NOT EXISTS by_event ON runs(s,event);
CREATE INDEX IF NOT EXISTS expiring ON runs(until_ms) WHERE state='running';
CREATE INDEX IF NOT EXISTS by_actor ON runs(s,actor,state);
CREATE INDEX IF NOT EXISTS by_dialogue ON runs(s,actor,policy,access,memory,anchor)
 WHERE state='committed' AND reason='answer';
CREATE INDEX IF NOT EXISTS scope_running ON runs(s,state);
CREATE TABLE IF NOT EXISTS features(
 s TEXT NOT NULL REFERENCES scopes, name TEXT NOT NULL, enabled INTEGER NOT NULL,
 PRIMARY KEY(s,name)
);
CREATE TABLE IF NOT EXISTS participation(
 s TEXT PRIMARY KEY REFERENCES scopes, free INTEGER NOT NULL, echo INTEGER NOT NULL, bubble INTEGER NOT NULL,
 cooldown_s INTEGER NOT NULL, max_daily INTEGER NOT NULL, quiet_s INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS participation_runs(
 s TEXT NOT NULL, run TEXT NOT NULL, mode TEXT NOT NULL, at INTEGER NOT NULL,
 PRIMARY KEY(s,run), FOREIGN KEY(s,run) REFERENCES runs(s,id)
);
CREATE INDEX IF NOT EXISTS group_admission ON participation_runs(s,at);
CREATE TABLE IF NOT EXISTS fragments(
 s TEXT NOT NULL, run TEXT NOT NULL, event TEXT NOT NULL, position INTEGER NOT NULL,
 PRIMARY KEY(s,event), UNIQUE(s,run,position),
 FOREIGN KEY(s,run) REFERENCES runs(s,id), FOREIGN KEY(s,event) REFERENCES events(s,key)
);
CREATE TABLE IF NOT EXISTS recall_policy(
 s TEXT PRIMARY KEY REFERENCES scopes, mode TEXT NOT NULL, max_daily INTEGER NOT NULL, timeout_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS clues(
 s TEXT NOT NULL, run TEXT NOT NULL, revision INTEGER NOT NULL, day INTEGER NOT NULL, terms TEXT NOT NULL,
 PRIMARY KEY(s,run), FOREIGN KEY(s,run) REFERENCES runs(s,id)
);
CREATE INDEX IF NOT EXISTS clues_per_day ON clues(s,day);
CREATE TABLE IF NOT EXISTS media_wait(
 s TEXT NOT NULL, run TEXT NOT NULL, event TEXT NOT NULL, ordinal INTEGER NOT NULL,
 PRIMARY KEY(s,run,event,ordinal), FOREIGN KEY(s,run) REFERENCES runs(s,id),
 FOREIGN KEY(s,event,ordinal) REFERENCES media(s,event,ordinal)
);
CREATE INDEX IF NOT EXISTS pending_media ON media_wait(s,event,ordinal);
CREATE TABLE IF NOT EXISTS usage_policy(
 s TEXT PRIMARY KEY REFERENCES scopes, personal_facts INTEGER NOT NULL, shared_facts INTEGER NOT NULL,
 max_calls INTEGER NOT NULL, daily_calls INTEGER NOT NULL, per_turn INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_usage(
 s TEXT NOT NULL REFERENCES scopes, day INTEGER NOT NULL, calls INTEGER NOT NULL, PRIMARY KEY(s,day)
);
CREATE TABLE IF NOT EXISTS model_usage(
 ticket INTEGER PRIMARY KEY, s TEXT NOT NULL REFERENCES scopes, run TEXT NOT NULL,
 stage TEXT NOT NULL, day INTEGER NOT NULL, started INTEGER NOT NULL, state TEXT NOT NULL,
 reserved INTEGER NOT NULL, nano INTEGER NOT NULL DEFAULT 0, inputs INTEGER NOT NULL DEFAULT 0,
 cached INTEGER NOT NULL DEFAULT 0, outputs INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS cost_by_day ON model_usage(day,s);
CREATE INDEX IF NOT EXISTS cost_by_run ON model_usage(s,run);
CREATE TABLE IF NOT EXISTS run_budget(
 s TEXT NOT NULL, run TEXT NOT NULL, reserved INTEGER NOT NULL,
 PRIMARY KEY(s,run), FOREIGN KEY(s,run) REFERENCES runs(s,id)
);
CREATE TABLE IF NOT EXISTS amendments(
 s TEXT NOT NULL, run TEXT NOT NULL, revision INTEGER NOT NULL, event TEXT NOT NULL,
 PRIMARY KEY(s,run,revision), UNIQUE(s,event),
 FOREIGN KEY(s,run) REFERENCES runs(s,id), FOREIGN KEY(s,event) REFERENCES events(s,key)
);
CREATE TABLE IF NOT EXISTS reports(
 s TEXT NOT NULL, id TEXT NOT NULL, memory INTEGER NOT NULL, data TEXT NOT NULL,
 PRIMARY KEY(s,id), FOREIGN KEY(s,id) REFERENCES runs(s,id)
);
CREATE TABLE IF NOT EXISTS derived_outputs(
 s TEXT NOT NULL, run TEXT NOT NULL, purpose TEXT NOT NULL,
 PRIMARY KEY(s,run), FOREIGN KEY(s,run) REFERENCES runs(s,id)
);
CREATE TABLE IF NOT EXISTS facts(
 s TEXT NOT NULL REFERENCES scopes, id TEXT NOT NULL, revision INTEGER NOT NULL, ref TEXT NOT NULL,
 shared INTEGER NOT NULL, subject TEXT NOT NULL, member TEXT NOT NULL, text TEXT NOT NULL,
 created INTEGER NOT NULL, active INTEGER NOT NULL, forgotten INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(s,id,revision), UNIQUE(s,ref)
);
CREATE INDEX IF NOT EXISTS visible_facts ON facts(s,shared,subject,active,created);
CREATE TABLE IF NOT EXISTS fact_evidence(
 s TEXT NOT NULL, fact TEXT NOT NULL, revision INTEGER NOT NULL, source TEXT NOT NULL,
 PRIMARY KEY(s,fact,revision,source), UNIQUE(s,source),
 FOREIGN KEY(s,fact,revision) REFERENCES facts(s,id,revision), FOREIGN KEY(s,source) REFERENCES events(s,key)
);
CREATE TABLE IF NOT EXISTS profile_policy(
 s TEXT PRIMARY KEY REFERENCES scopes, enabled INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS profile_fields(
 s TEXT NOT NULL REFERENCES scopes, actor TEXT NOT NULL, field TEXT NOT NULL, value TEXT NOT NULL,
 origin TEXT NOT NULL, fact TEXT NOT NULL, version INTEGER NOT NULL, revision INTEGER NOT NULL,
 active INTEGER NOT NULL, PRIMARY KEY(s,actor,field),
 FOREIGN KEY(origin,fact,version) REFERENCES facts(s,id,revision)
);
CREATE INDEX IF NOT EXISTS profile_origin ON profile_fields(origin,fact) WHERE active;
CREATE TABLE IF NOT EXISTS conversation_resets(
 s TEXT NOT NULL REFERENCES scopes, actor TEXT NOT NULL, through_seq INTEGER NOT NULL, PRIMARY KEY(s,actor)
);
CREATE TABLE IF NOT EXISTS personas(
 s TEXT PRIMARY KEY REFERENCES scopes, name TEXT NOT NULL, style TEXT NOT NULL, voice TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox(
 s TEXT NOT NULL, id TEXT NOT NULL, run TEXT NOT NULL, part INTEGER NOT NULL,
 kind TEXT NOT NULL, text TEXT NOT NULL, asset TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('pending','leased','submitting','uncertain','confirmed',
       'cancelled','failed','expired')),
 ready INTEGER NOT NULL, expires INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 current TEXT, until_ms INTEGER, PRIMARY KEY(s,id), UNIQUE(s,run,part),
 FOREIGN KEY(s,run) REFERENCES runs(s,id)
);
CREATE INDEX IF NOT EXISTS send_queue ON outbox(s,state,ready);
CREATE TABLE IF NOT EXISTS run_links(
 s TEXT NOT NULL, child TEXT NOT NULL, parent TEXT NOT NULL, kind TEXT NOT NULL,
 until_ms INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(s,child), CHECK(child!=parent),
 FOREIGN KEY(s,child) REFERENCES runs(s,id), FOREIGN KEY(s,parent) REFERENCES runs(s,id)
);
CREATE INDEX IF NOT EXISTS by_parent ON run_links(s,parent);
CREATE TRIGGER IF NOT EXISTS wake_dependent AFTER UPDATE OF state ON outbox
 WHEN NEW.part=0 AND NEW.state IN ('confirmed','failed','uncertain','cancelled','expired')
 BEGIN
    UPDATE runs SET ready=0 WHERE s=NEW.s AND state='queued' AND reason='waiting_report'
    AND id IN (SELECT child FROM run_links WHERE s=NEW.s AND parent=NEW.run AND kind='report');
 END;
CREATE TABLE IF NOT EXISTS attempts(
 s TEXT NOT NULL, id TEXT NOT NULL, item TEXT NOT NULL, number INTEGER NOT NULL,
 device TEXT NOT NULL, claimed INTEGER NOT NULL, begun INTEGER, result TEXT,
 PRIMARY KEY(s,id), UNIQUE(s,item,number), FOREIGN KEY(s,item) REFERENCES outbox(s,id)
);
CREATE TABLE IF NOT EXISTS adapter_sessions(
 s TEXT NOT NULL REFERENCES scopes, device TEXT NOT NULL, instance TEXT NOT NULL,
 lease TEXT NOT NULL, seen INTEGER NOT NULL, read TEXT NOT NULL, desktop TEXT NOT NULL,
 pending INTEGER NOT NULL, blocked INTEGER NOT NULL, receipts INTEGER NOT NULL, rejected INTEGER NOT NULL,
 PRIMARY KEY(s,device)
);
CREATE TABLE IF NOT EXISTS attempt_leases(
 s TEXT NOT NULL, attempt TEXT NOT NULL, lease TEXT NOT NULL,
 PRIMARY KEY(s,attempt), FOREIGN KEY(s,attempt) REFERENCES attempts(s,id)
);
CREATE TABLE IF NOT EXISTS receipts(
 s TEXT NOT NULL, attempt TEXT NOT NULL, result TEXT NOT NULL, received INTEGER NOT NULL,
 PRIMARY KEY(s,attempt,result), FOREIGN KEY(s,attempt) REFERENCES attempts(s,id)
);
CREATE TABLE IF NOT EXISTS senders(
 account TEXT PRIMARY KEY, device TEXT NOT NULL, until_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS trace(
 seq INTEGER PRIMARY KEY, s TEXT NOT NULL, run TEXT NOT NULL, stage TEXT NOT NULL,
 code TEXT NOT NULL, at INTEGER NOT NULL, tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL,
 FOREIGN KEY(s,run) REFERENCES runs(s,id)
);
CREATE INDEX IF NOT EXISTS scope_trace ON trace(s,at);
CREATE INDEX IF NOT EXISTS run_trace ON trace(s,run,seq);
-- A single scheduled occurrence has no following time (0). Keep it cancellable
-- until generation and all pending submissions finish. Non-clock plans use -1.
CREATE VIEW IF NOT EXISTS open_jobs AS
 SELECT j.* FROM jobs j WHERE j.state!='cancelled' AND (j.next_at!=0 OR EXISTS (
   SELECT 1 FROM runs r WHERE r.s=j.s AND r.job=j.id AND r.job_rev=j.revision AND
   (r.state IN ('queued','running') OR EXISTS (
      SELECT 1 FROM outbox o WHERE o.s=r.s AND o.run=r.id
      AND o.state IN ('pending','leased','submitting')
   ))
 ));
PRAGMA user_version=1;
"""


class Store:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if (self.root / "inspection.sqlite3").exists():
            raise Rejected("isolated_snapshot")
        self.path = self.root / "v3.sqlite3"
        if self.path.is_symlink():
            raise Rejected("unsafe_path")
        self._lock = threading.Lock()
        self._writer = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        db = self._writer
        db.row_factory = sqlite3.Row
        try:
            if db.execute("PRAGMA user_version").fetchone()[0] not in (0, 1):
                raise Rejected("unsupported_schema")
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
                if db.execute("PRAGMA application_id").fetchone()[0] != 0x57584133:
                    raise Rejected("foreign_database")
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript("BEGIN IMMEDIATE;\nPRAGMA application_id=0x57584133;\n" + _SCHEMA + "COMMIT;")
        except BaseException:
            db.close()
            raise

    def _try_begin(self):
        db = self._writer
        timeout = db.execute("PRAGMA busy_timeout").fetchone()[0]
        try:
            db.execute("PRAGMA busy_timeout=0")
            db.execute("BEGIN IMMEDIATE")
            return True
        except sqlite3.OperationalError as exc:
            if (getattr(exc, "sqlite_errorcode", 0) & 255) in (5, 6) or "locked" in str(exc).lower():
                return False
            raise
        finally:
            db.execute(f"PRAGMA busy_timeout={timeout}")

    @contextmanager
    def write(self, *, background=False):
        """Let an in-flight short transaction finish, but never park the indexer in a long queue."""
        require_host()
        if not self._lock.acquire(timeout=0.001 if background else -1):
            yield None
            return
        try:
            db = self._writer
            if background:
                if not self._try_begin():
                    yield None
                    return
            else:
                db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise
        finally:
            self._lock.release()

    @contextmanager
    def read(self):
        require_host()
        db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, isolation_level=None)
        db.execute("PRAGMA foreign_keys=ON")
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN")
            yield db
        finally:
            db.close()

    def close(self):
        require_host()
        with self._lock:
            self._writer.close()


def trace(db, s, run, stage, code, now, tokens_in=0, tokens_out=0):
    db.execute("INSERT INTO trace(s,run,stage,code,at,tokens_in,tokens_out) VALUES(?,?,?,?,?,?,?)",
               (s, run, stage, code, now, tokens_in, tokens_out))


def policy(db, s):
    row = db.execute("SELECT * FROM scopes WHERE s=?", (s,)).fetchone()
    if row is None or not row["enabled"]:
        raise Rejected("scope_disabled")
    return row


def capabilities(db, s, actor):
    return {r[0] for r in db.execute("SELECT capability FROM grants WHERE s=? AND actor=?", (s, actor))}


def grant_version(db, s, actor):
    row = db.execute("SELECT revision FROM members WHERE s=? AND actor=?", (s, actor)).fetchone()
    return row["revision"] if row else 0


def invalidate(db, s):
    db.execute("UPDATE scopes SET memory=memory+1 WHERE s=?", (s,))
    # A request queued behind a correction has not read anything yet. Let it start
    # against the new snapshot. Never re-authorize an in-flight run or cached output.
    db.execute(
        "UPDATE runs SET memory=(SELECT memory FROM scopes WHERE s=?) WHERE s=? AND state='queued' "
        "AND attempts=0 AND model_calls=0 AND decision IS NULL AND job IS NULL AND NOT EXISTS "
        "(SELECT 1 FROM fragments f JOIN events p ON f.s=p.s AND f.event=p.key "
        "WHERE f.s=runs.s AND f.run=runs.id AND p.excluded) AND NOT EXISTS "
        "(SELECT 1 FROM events e WHERE e.s=runs.s AND e.key=runs.event AND e.excluded)",
        (s, s),
    )


def valid(db, run):
    row = db.execute("SELECT enabled,policy,memory FROM scopes WHERE s=?", (run["s"],)).fetchone()
    if not row or not row["enabled"]:
        return False
    if run["job"]:
        job = db.execute("SELECT period,owner,json_extract(rule,'$.kind') AS kind FROM jobs WHERE s=? AND id=? AND state='active' AND revision=?",
                         (run["s"], run["job"], run["job_rev"])).fetchone()
        if not job or job["owner"] != run["actor"]:
            return False
        # Fixed notifications depend only on the live plan. Disabling scheduling,
        # removing its grant or changing the plan revokes the job revision atomically.
        if run["state"] == "committed" and not job["period"] and job["kind"] not in ("event", "condition"):
            return True
    if row["policy"] != run["policy"]:
        return False
    if grant_version(db, run["s"], run["actor"]) != run["access"]:
        return False
    if row["memory"] != run["memory"] and (
        run["report_id"] or run["state"] != "committed"
        or db.execute("SELECT 1 FROM derived_outputs WHERE s=? AND run=?", (run["s"], run["id"])).fetchone()
    ):
        return False
    if not run["job"] and db.execute(
        "SELECT 1 FROM conversation_resets WHERE s=? AND actor=? AND through_seq>?",
        (run["s"], run["actor"], run["through_seq"]),
    ).fetchone() and (run["state"] != "committed" or db.execute(
        "SELECT 1 FROM derived_outputs WHERE s=? AND run=?", (run["s"], run["id"])
    ).fetchone()):
        return False
    return True
