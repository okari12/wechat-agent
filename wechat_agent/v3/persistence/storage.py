"""A single V3 file. Never migrate or open a V2 database as the V3 store."""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from ..activity import schema as activity_schema
from ..activity.trace_detail import packed
from ..contracts import Rejected
from ..execution.schema import EXECUTION_SCHEMA, upgrade_receipts
from ..host.hooks import require_host
from ..knowledge import schema as knowledge_schema
from ..recollection.schema import SCHEMA as TEXT_INDEX_SCHEMA
from .readers import Readers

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
CREATE TABLE IF NOT EXISTS group_files(
 s TEXT NOT NULL,event TEXT NOT NULL,part TEXT NOT NULL,ticket TEXT NOT NULL,ext TEXT NOT NULL,
 expires INTEGER NOT NULL,policy INTEGER NOT NULL,access INTEGER NOT NULL,sha TEXT DEFAULT '',
 content BLOB,meta TEXT,private TEXT,PRIMARY KEY(s,event,part),UNIQUE(s,ticket),
 FOREIGN KEY(s,event) REFERENCES events(s,key) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS group_file_expiry ON group_files(expires);
CREATE INDEX IF NOT EXISTS event_names ON events(s,author,seq);
CREATE INDEX IF NOT EXISTS event_member ON events(s,actor,at,seq);
CREATE INDEX IF NOT EXISTS replies ON events(s,reply_to,seq) WHERE reply_to!='';
CREATE INDEX IF NOT EXISTS live_sequence ON events(s,seq) WHERE origin='live';
CREATE TABLE IF NOT EXISTS open_mentions(
 s TEXT NOT NULL, actor TEXT NOT NULL, event TEXT NOT NULL, at INTEGER NOT NULL,
 expires INTEGER NOT NULL, policy INTEGER NOT NULL, access INTEGER NOT NULL,
 PRIMARY KEY(s,actor), FOREIGN KEY(s,event) REFERENCES events(s,key)
);
CREATE TABLE IF NOT EXISTS mention_candidates(
 s TEXT NOT NULL, actor TEXT NOT NULL, event TEXT NOT NULL, expires INTEGER NOT NULL,
 policy INTEGER NOT NULL, memory INTEGER NOT NULL, access INTEGER NOT NULL,
 PRIMARY KEY(s,actor,event), FOREIGN KEY(s,event) REFERENCES events(s,key)
);
CREATE INDEX IF NOT EXISTS mention_expiry ON mention_candidates(s,expires);
CREATE TABLE IF NOT EXISTS bound_inputs(
 s TEXT NOT NULL, run TEXT NOT NULL, source TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('image','text')),
 PRIMARY KEY(s,run), UNIQUE(s,source), FOREIGN KEY(s,source) REFERENCES events(s,key),
 FOREIGN KEY(s,run) REFERENCES runs(s,id)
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
 generation INTEGER NOT NULL, incomplete INTEGER NOT NULL, reason TEXT NOT NULL DEFAULT '',
 PRIMARY KEY(s,event,ordinal), UNIQUE(s,ticket),
 FOREIGN KEY(s,event) REFERENCES events(s,key)
);
CREATE INDEX IF NOT EXISTS media_hash ON media(s,sha);
CREATE TABLE IF NOT EXISTS media_renewals(
 s TEXT NOT NULL, event TEXT NOT NULL, run TEXT NOT NULL,
 PRIMARY KEY(s,event), UNIQUE(s,run), FOREIGN KEY(s,run) REFERENCES bound_inputs(s,run)
);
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
CREATE TABLE IF NOT EXISTS job_bindings(
 s TEXT NOT NULL, job TEXT NOT NULL, objective TEXT NOT NULL, connection TEXT NOT NULL,
 PRIMARY KEY(s,job), FOREIGN KEY(s,job) REFERENCES jobs(s,id)
);
CREATE TABLE IF NOT EXISTS job_authority(
 s TEXT NOT NULL, job TEXT NOT NULL, owner TEXT NOT NULL, snapshot TEXT NOT NULL,
 PRIMARY KEY(s,job), FOREIGN KEY(s,job) REFERENCES job_bindings(s,job) ON DELETE CASCADE
);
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
CREATE TABLE IF NOT EXISTS dispatch_turn(
 s TEXT NOT NULL REFERENCES scopes, lane TEXT NOT NULL CHECK(lane IN ('chat','share')),
 tick INTEGER NOT NULL, run TEXT NOT NULL, lease TEXT NOT NULL, PRIMARY KEY(s,lane)
);
CREATE INDEX IF NOT EXISTS dispatch_clock ON dispatch_turn(lane,tick);
-- A model-selected reference is material for one turn, never an authored quote or a write mandate.
CREATE TABLE IF NOT EXISTS media_refs(
 s TEXT NOT NULL, run TEXT NOT NULL, event TEXT NOT NULL, ticket TEXT NOT NULL DEFAULT '',
 PRIMARY KEY(s,run), FOREIGN KEY(s,run) REFERENCES runs(s,id), FOREIGN KEY(s,event) REFERENCES events(s,key)
);
CREATE INDEX IF NOT EXISTS media_ref_source ON media_refs(s,event);
CREATE TABLE IF NOT EXISTS clip_inputs(
 s TEXT NOT NULL, run TEXT NOT NULL, event TEXT NOT NULL, ticket TEXT NOT NULL, expires INTEGER NOT NULL,
 state TEXT NOT NULL DEFAULT 'pending', sha TEXT NOT NULL DEFAULT '', content BLOB, transcript TEXT,
 PRIMARY KEY(s,run), UNIQUE(s,ticket), FOREIGN KEY(s,run) REFERENCES runs(s,id),
 FOREIGN KEY(s,event) REFERENCES events(s,key)
);
CREATE INDEX IF NOT EXISTS clip_source ON clip_inputs(s,event);
CREATE TRIGGER IF NOT EXISTS release_clip AFTER UPDATE OF state,revision ON runs
 WHEN NEW.state NOT IN ('queued','running') OR NEW.revision!=OLD.revision BEGIN
 DELETE FROM clip_inputs WHERE s=NEW.s AND run=NEW.id;
END;
CREATE TRIGGER IF NOT EXISTS exclude_clip AFTER UPDATE OF excluded ON events
 WHEN NEW.excluded AND NOT OLD.excluded BEGIN
 UPDATE runs SET state='cancelled',reason='access_changed',lease=NULL,until_ms=NULL
 WHERE s=NEW.s AND id IN (SELECT run FROM clip_inputs WHERE s=NEW.s AND event=NEW.key);
END;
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
-- rowid orders ties and late receipts cannot move an old request ahead of the new one.
CREATE INDEX IF NOT EXISTS recent_activity ON runs(s,actor);
CREATE INDEX IF NOT EXISTS recent_dialogue ON runs(s,actor,policy,access,memory,anchor)
 WHERE state='committed' AND reason IN ('answer','speak');
DROP INDEX IF EXISTS by_dialogue;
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
CREATE TABLE IF NOT EXISTS file_wait(
 s TEXT NOT NULL,run TEXT NOT NULL,event TEXT NOT NULL,revision INTEGER NOT NULL,
 PRIMARY KEY(s,run),FOREIGN KEY(s,run) REFERENCES runs(s,id)
);
CREATE TRIGGER IF NOT EXISTS clear_file_wait AFTER UPDATE OF state,revision ON runs
 WHEN NEW.state!='queued' OR NEW.revision!=OLD.revision BEGIN
 DELETE FROM file_wait WHERE s=NEW.s AND run=NEW.id;
END;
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
CREATE UNIQUE INDEX IF NOT EXISTS one_hosted_image ON model_usage(s,run) WHERE stage='hosted_image';
CREATE UNIQUE INDEX IF NOT EXISTS one_hosted_search ON model_usage(s,run) WHERE stage='hosted_search';
CREATE TABLE IF NOT EXISTS hosted_suspensions(
 verification TEXT PRIMARY KEY, ticket INTEGER NOT NULL REFERENCES model_usage
);
CREATE TABLE IF NOT EXISTS run_budget(
 s TEXT NOT NULL, run TEXT NOT NULL, reserved INTEGER NOT NULL,
 PRIMARY KEY(s,run), FOREIGN KEY(s,run) REFERENCES runs(s,id)
);
CREATE TABLE IF NOT EXISTS amendments(
 s TEXT NOT NULL, run TEXT NOT NULL, revision INTEGER NOT NULL, event TEXT NOT NULL,
 PRIMARY KEY(s,run,revision), UNIQUE(s,event),
 FOREIGN KEY(s,run) REFERENCES runs(s,id), FOREIGN KEY(s,event) REFERENCES events(s,key)
);
CREATE TABLE IF NOT EXISTS report_requests(
 s TEXT NOT NULL, run TEXT NOT NULL, revision INTEGER NOT NULL, fingerprint TEXT NOT NULL,
 anchor INTEGER NOT NULL, leader TEXT NOT NULL, detached INTEGER NOT NULL,
 PRIMARY KEY(s,run), FOREIGN KEY(s,run) REFERENCES runs(s,id), FOREIGN KEY(s,leader) REFERENCES runs(s,id)
);
CREATE INDEX IF NOT EXISTS report_equivalent ON report_requests(s,fingerprint,anchor);
CREATE INDEX IF NOT EXISTS report_waiters ON report_requests(s,leader);
CREATE VIEW IF NOT EXISTS current_report_requests AS
 SELECT q.* FROM report_requests q
 JOIN runs r ON r.s=q.s AND r.id=q.run AND r.revision=q.revision
 JOIN report_requests owner ON owner.s=q.s AND owner.run=q.leader AND owner.leader=owner.run
     AND owner.fingerprint=q.fingerprint
 JOIN runs base ON base.s=owner.s AND base.id=owner.run AND base.revision=owner.revision
 WHERE (r.state IN ('queued','running') OR (r.state='committed' AND r.report_id=base.id))
 AND (base.state IN ('queued','running') OR (base.state='committed' AND base.report_id=base.id));
CREATE TRIGGER IF NOT EXISTS unlink_revised_reports AFTER UPDATE OF revision ON runs
 WHEN OLD.revision!=NEW.revision BEGIN
 UPDATE runs SET ready=0 WHERE s=NEW.s AND state='queued' AND reason='waiting_group'
 AND id IN (SELECT run FROM report_requests q WHERE q.s=NEW.s AND q.leader=NEW.id AND q.run!=q.leader);
 DELETE FROM report_requests WHERE s=NEW.s AND leader=NEW.id AND run!=leader;
END;
CREATE TRIGGER IF NOT EXISTS invalidate_report_subscription AFTER UPDATE OF state ON runs
 WHEN NEW.state NOT IN ('queued','running') AND NEW.report_id IS NULL BEGIN
 DELETE FROM report_requests WHERE s=NEW.s AND run=NEW.id AND leader!=run;
END;
CREATE TRIGGER IF NOT EXISTS withdraw_unwanted_report AFTER DELETE ON report_requests
 WHEN OLD.run!=OLD.leader AND EXISTS(
    SELECT 1 FROM report_requests WHERE s=OLD.s AND run=OLD.leader AND detached)
 AND NOT EXISTS(SELECT 1 FROM current_report_requests WHERE s=OLD.s AND leader=OLD.leader AND NOT detached)
 BEGIN
 UPDATE outbox SET state='cancelled' WHERE s=OLD.s AND run=OLD.leader AND state IN ('pending','leased');
END;
CREATE TRIGGER IF NOT EXISTS wake_report_request AFTER UPDATE OF state,revision ON runs
 WHEN NEW.state NOT IN ('queued','running') OR OLD.revision!=NEW.revision BEGIN
 UPDATE runs SET ready=0 WHERE s=NEW.s AND state='queued' AND reason='waiting_group'
 AND id IN (SELECT run FROM report_requests q WHERE q.s=NEW.s AND q.leader=NEW.id AND q.run!=q.leader);
 DELETE FROM report_requests WHERE s=NEW.s AND run=NEW.id AND revision!=NEW.revision;
END;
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
CREATE TABLE IF NOT EXISTS group_options(
 s TEXT PRIMARY KEY REFERENCES scopes(s), personas TEXT NOT NULL, member_repeat INTEGER NOT NULL,
 defaults TEXT NOT NULL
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
CREATE TABLE IF NOT EXISTS clarification_holds(
 s TEXT NOT NULL, parent TEXT NOT NULL, question TEXT NOT NULL, PRIMARY KEY(s,parent),
 FOREIGN KEY(s,parent) REFERENCES runs(s,id), FOREIGN KEY(s,question) REFERENCES runs(s,id)
);
CREATE TRIGGER IF NOT EXISTS release_finished_hold AFTER UPDATE OF state ON runs
 WHEN NEW.state NOT IN ('queued','running') BEGIN
 DELETE FROM clarification_holds WHERE s=NEW.s AND parent=NEW.id;
END;
CREATE TRIGGER IF NOT EXISTS wake_dependent AFTER UPDATE OF state ON outbox
 WHEN NEW.part=0 AND NEW.state IN ('confirmed','failed','uncertain','cancelled','expired')
 BEGIN
    UPDATE runs SET ready=0 WHERE s=NEW.s AND state='queued' AND reason='waiting_report'
    AND id IN (SELECT child FROM run_links WHERE s=NEW.s AND parent=NEW.run AND kind='report');
 END;
CREATE TRIGGER IF NOT EXISTS wake_shared_dependent AFTER UPDATE OF state ON outbox
 WHEN NEW.part=0 AND NEW.state IN ('confirmed','failed','uncertain','cancelled','expired')
 BEGIN
    UPDATE runs SET ready=0 WHERE s=NEW.s AND state='queued' AND reason='waiting_report'
    AND id IN (SELECT l.child FROM current_report_requests q JOIN run_links l ON l.s=q.s AND l.parent=q.run
      WHERE q.s=NEW.s AND q.leader=NEW.run AND q.leader!=q.run AND l.kind='report');
 END;
CREATE TABLE IF NOT EXISTS attempts(
 s TEXT NOT NULL, id TEXT NOT NULL, item TEXT NOT NULL, number INTEGER NOT NULL,
 device TEXT NOT NULL, claimed INTEGER NOT NULL, begun INTEGER, result TEXT,
 PRIMARY KEY(s,id), UNIQUE(s,item,number), FOREIGN KEY(s,item) REFERENCES outbox(s,id)
);
CREATE TABLE IF NOT EXISTS address_attempts(
 s TEXT NOT NULL, attempt TEXT NOT NULL, plan TEXT NOT NULL, PRIMARY KEY(s,attempt),
 FOREIGN KEY(s,attempt) REFERENCES attempts(s,id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS adapter_sessions(
 s TEXT NOT NULL REFERENCES scopes, device TEXT NOT NULL, instance TEXT NOT NULL,
 lease TEXT NOT NULL, seen INTEGER NOT NULL, read TEXT NOT NULL, desktop TEXT NOT NULL,
 pending INTEGER NOT NULL, blocked INTEGER NOT NULL, receipts INTEGER NOT NULL, rejected INTEGER NOT NULL,
 detail TEXT NOT NULL DEFAULT '', PRIMARY KEY(s,device)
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
 detail TEXT NOT NULL DEFAULT '', FOREIGN KEY(s,run) REFERENCES runs(s,id)
);
CREATE TRIGGER IF NOT EXISTS trace_outbox_ready AFTER INSERT ON outbox WHEN NEW.part=0 BEGIN
 INSERT INTO trace(s,run,stage,code,at,tokens_in,tokens_out) VALUES(NEW.s,NEW.run,'delivery','enqueued',NEW.ready,0,0);
END;
CREATE INDEX IF NOT EXISTS scope_trace ON trace(s,at);
CREATE INDEX IF NOT EXISTS run_trace ON trace(s,run,seq);
-- A single scheduled occurrence has no following time (0). Keep it cancellable
-- until generation and all pending submissions finish. Non-clock plans use -1.
-- Replace the legacy definition on upgrade. A failure notice is not pending work.
DROP VIEW IF EXISTS open_jobs;
CREATE VIEW open_jobs AS
 SELECT j.* FROM jobs j WHERE j.state!='cancelled' AND (j.next_at!=0 OR EXISTS (
   SELECT 1 FROM runs r WHERE r.s=j.s AND r.job=j.id AND r.job_rev=j.revision AND
   (r.state IN ('queued','running') OR EXISTS (
      SELECT 1 FROM outbox o WHERE o.s=r.s AND o.run=r.id AND o.part>=0
      AND o.state IN ('pending','leased','submitting')
   ))
 ));
PRAGMA user_version=1;
""" + EXECUTION_SCHEMA + knowledge_schema.MEMORY_SCHEMA + TEXT_INDEX_SCHEMA + knowledge_schema.SCHEMA + activity_schema.SCHEMA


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
        self._readers = Readers(self.path)
        self._writer = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        db = self._writer
        db.row_factory = sqlite3.Row
        try:
            if db.execute("PRAGMA user_version").fetchone()[0] not in (0, 1):
                raise Rejected("unsupported_schema")
            if (
                db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone()
                and db.execute("PRAGMA application_id").fetchone()[0] != 0x57584133
            ):
                raise Rejected("foreign_database")
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript("BEGIN IMMEDIATE;\nPRAGMA application_id=0x57584133;\n" + _SCHEMA)
            _upgrade_permissions(db)
            knowledge_schema.upgrade_slots(db)
            knowledge_schema.install_topics(db)
            db.execute(activity_schema.PRIVATE_NOTE_TRIGGER)
            upgrade_receipts(db)
            # Old agent jobs have no provable permission ceiling. Never adopt today's grants.
            db.execute("UPDATE jobs SET state='paused',revision=revision+1 WHERE state='active' AND format='agent' "
                       "AND NOT EXISTS(SELECT 1 FROM job_authority a WHERE a.s=jobs.s AND a.job=jobs.id)")
            # Additive migration under the writer lock. A legacy row has no inferred device proof.
            for table, fields in (
                ("outbox", ("requested", "actual", "fallback_reason", "receipt")),
                ("trace", ("detail",)), ("adapter_sessions", ("detail",)), ("media", ("reason",)),
            ):
                columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                for field in fields:
                    if field not in columns:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {field} TEXT NOT NULL DEFAULT ''")
            db.commit()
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
        with self._readers.read() as view:
            yield view

    def close(self):
        require_host()
        with self._lock:
            self._readers.close()
            self._writer.close()


def trace(db, s, run, stage, code, at, *, tokens_in=0, tokens_out=0, detail=None):
    db.execute("INSERT INTO trace(s,run,stage,code,at,tokens_in,tokens_out,detail) VALUES(?,?,?,?,?,?,?,?)",
               (s, run, stage, code, at, tokens_in, tokens_out, packed(detail)))


def policy(db, s):
    row = db.execute("SELECT * FROM scopes WHERE s=?", (s,)).fetchone()
    if row is None or not row["enabled"]:
        raise Rejected("scope_disabled")
    return row


def _upgrade_permissions(db):
    """Old grants were positive-only. An edited, emptied list was a full revocation."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='member_denials'").fetchone():
        return
    from ..policy.features import INHERITED

    db.execute("CREATE TABLE member_denials(s TEXT NOT NULL REFERENCES scopes, actor TEXT NOT NULL, "
               "capability TEXT NOT NULL, PRIMARY KEY(s,actor,capability))")
    db.executemany(
        "INSERT INTO member_denials SELECT m.s,m.actor,? FROM members m JOIN scopes sc USING(s) "
        "WHERE sc.kind='group' AND m.revision>0 AND NOT EXISTS "
        "(SELECT 1 FROM grants g WHERE g.s=m.s AND g.actor=m.actor)",
        ((cap,) for cap in INHERITED),
    )


def overrides(db, s, actor):
    granted, denied = set(), set()
    for cap, negative in db.execute(
        "SELECT capability,0 FROM grants WHERE s=? AND actor=? UNION ALL "
        "SELECT capability,1 FROM member_denials WHERE s=? AND actor=?", (s, actor, s, actor)
    ):
        (denied if negative else granted).add(cap)
    return granted, denied


def member_scope(db, s, actor):
    """A live event or a host-bound member establishes identity only in this scope."""
    if not actor or actor == "notify@all":
        return None
    return db.execute(
        "SELECT * FROM scopes WHERE s=? AND enabled AND account!=? AND "
        "((kind='dm' AND peer=?) OR (kind='group' AND ("
        "EXISTS(SELECT 1 FROM members WHERE s=? AND actor=?) OR "
        "EXISTS(SELECT 1 FROM events WHERE s=? AND actor=? AND NOT excluded "
        "AND origin='live' AND kind NOT IN ('bot','system')))))",
        (s, actor, actor, s, actor, s, actor),
    ).fetchone()


def capabilities(db, s, actor):
    from ..policy.features import room_capabilities

    room = member_scope(db, s, actor)
    if not room:
        return set()
    defaults, enabled = room_capabilities(db, room)
    granted, denied = overrides(db, s, actor)
    return ((defaults | granted) - denied) & enabled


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
        "(SELECT 1 FROM bound_inputs b WHERE b.s=runs.s AND b.run=runs.id) AND NOT EXISTS "
        "(SELECT 1 FROM clip_inputs c WHERE c.s=runs.s AND c.run=runs.id) AND NOT EXISTS "
        "(SELECT 1 FROM fragments f JOIN events p ON f.s=p.s AND f.event=p.key "
        "WHERE f.s=runs.s AND f.run=runs.id AND p.excluded) AND NOT EXISTS "
        "(SELECT 1 FROM events e WHERE e.s=runs.s AND e.key=runs.event AND e.excluded)",
        (s, s),
    )


def valid(db, run, *, now=None):
    if now is not None and not knowledge_schema.valid_at(db,run,now):
        return False
    row = db.execute("SELECT enabled,policy,memory FROM scopes WHERE s=?", (run["s"],)).fetchone()
    if not row or not row["enabled"]:
        return False
    if run["job"]:
        job = db.execute("SELECT period,owner,format,rule,json_extract(rule,'$.kind') AS kind FROM jobs WHERE s=? AND id=? AND state='active' AND revision=?",
                         (run["s"], run["job"], run["job_rev"])).fetchone()
        if not job or job["owner"] != run["actor"]:
            return False
        # Only fixed notifications can depend solely on the live plan. Native work
        # must still match the bound task, connection and access snapshots at delivery.
        if job["format"] == "agent":
            from ..scheduling import job_tasks
            try:
                job_tasks.load(db, run)
            except Rejected:
                return False
        elif run["state"] == "committed" and not job["period"] and job["kind"] not in ("event", "condition"):
            import json

            from ..scheduling import policy as schedule_policy
            try:
                schedule_policy.permit(db, run["s"], run["actor"], "", policy(db, run["s"])["kind"],
                                       json.loads(job["rule"]), "")
            except Rejected:
                return False
            return True
    if row["policy"] != run["policy"]:
        return False
    if grant_version(db, run["s"], run["actor"]) != run["access"]:
        return False
    if row["memory"] != run["memory"] and (
        run["report_id"] or run["state"] != "committed" or (run["job"] and job["format"] == "agent")
        or db.execute("SELECT 1 FROM derived_outputs WHERE s=? AND run=?", (run["s"], run["id"])).fetchone()
    ):
        return False
    if run["job"]:
        return True
    reset = db.execute(
        "SELECT 1 FROM conversation_resets WHERE s=? AND actor=? AND through_seq>?",
        (run["s"], run["actor"], run["through_seq"]),
    ).fetchone()
    return not reset or (
        run["state"] == "committed"
        and db.execute(
            "SELECT 1 FROM derived_outputs WHERE s=? AND run=?", (run["s"], run["id"])
        ).fetchone() is None
    )
