"""Idempotent SQLite additions for the observation loop, expiring material and receipts."""

RECEIPTS = """
CREATE TABLE IF NOT EXISTS schedule_receipts(
 s TEXT NOT NULL, run TEXT NOT NULL, job TEXT NOT NULL, ref TEXT NOT NULL, suffix INTEGER NOT NULL,
 live INTEGER NOT NULL DEFAULT 1 CHECK(live IN (0,1)),
 PRIMARY KEY(s,run,job), FOREIGN KEY(s,run) REFERENCES runs(s,id), FOREIGN KEY(s,job) REFERENCES jobs(s,id)
);
CREATE INDEX IF NOT EXISTS active_schedule_receipt ON schedule_receipts(s,job) WHERE live;
"""

EXECUTION_SCHEMA = """
CREATE TABLE IF NOT EXISTS read_runs(
 s TEXT NOT NULL, run TEXT NOT NULL, connection TEXT NOT NULL, started INTEGER,
 tools INTEGER NOT NULL DEFAULT 0, checkpoint TEXT, lane TEXT NOT NULL DEFAULT 'chat',
 PRIMARY KEY(s,run), FOREIGN KEY(s,run) REFERENCES runs(s,id)
);
-- The admission clock belongs to the request, not to a worker or revision.
CREATE TABLE IF NOT EXISTS task_work(
 s TEXT NOT NULL, run TEXT NOT NULL, cutoff INTEGER NOT NULL,
 phase TEXT NOT NULL DEFAULT 'light' CHECK(phase IN ('light','waiting','held','done')),
 stage TEXT NOT NULL DEFAULT '', quiet INTEGER NOT NULL DEFAULT 0, notice TEXT,
 PRIMARY KEY(s,run), FOREIGN KEY(s,run) REFERENCES read_runs(s,run) ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS one_heavy_per_group ON task_work(s) WHERE phase='held';
CREATE INDEX IF NOT EXISTS work_notices ON task_work(s,notice) WHERE notice IS NOT NULL;
CREATE TRIGGER IF NOT EXISTS close_work AFTER UPDATE OF state,revision ON runs
 WHEN (NEW.state NOT IN ('queued','running') OR NEW.revision!=OLD.revision)
 AND EXISTS(SELECT 1 FROM task_work WHERE s=NEW.s AND run=NEW.id) BEGIN
 UPDATE outbox SET state='cancelled' WHERE s=NEW.s AND state IN ('leased','pending')
   AND run=(SELECT notice FROM task_work WHERE s=NEW.s AND run=NEW.id);
 DELETE FROM task_work WHERE s=NEW.s AND run=NEW.id AND phase='light'
   AND NEW.state NOT IN ('queued','running');
 UPDATE task_work SET stage='', phase=CASE WHEN NEW.state IN ('queued','running') THEN phase ELSE 'done' END
   WHERE s=NEW.s AND run=NEW.id;
END;
CREATE TABLE IF NOT EXISTS diagnostic_steps(
 s TEXT NOT NULL, run TEXT NOT NULL, revision INTEGER NOT NULL, step INTEGER NOT NULL,
 tool TEXT NOT NULL, safe_code TEXT NOT NULL, attempts TEXT NOT NULL,
 PRIMARY KEY(s,run,revision,step), FOREIGN KEY(s,run) REFERENCES runs(s,id)
);
CREATE TABLE IF NOT EXISTS diagnostic_refs(
 s TEXT NOT NULL, run TEXT NOT NULL, source TEXT NOT NULL, revision INTEGER NOT NULL,
 expires INTEGER NOT NULL, public INTEGER NOT NULL, PRIMARY KEY(s,run),
 FOREIGN KEY(s,run) REFERENCES runs(s,id), FOREIGN KEY(s,source) REFERENCES runs(s,id)
);
CREATE INDEX IF NOT EXISTS latest_request ON runs(s,actor,anchor) WHERE event IS NOT NULL;
CREATE TABLE IF NOT EXISTS goal_results (
 s TEXT NOT NULL, run TEXT NOT NULL, revision INTEGER NOT NULL CHECK (revision >= 1),
 ordinal INTEGER NOT NULL CHECK (ordinal >= 1),
 kind TEXT NOT NULL CHECK (kind IN ('reading','schedule','attachment','computation','answer')),
 result TEXT NOT NULL CHECK (result IN ('completed','partial','failed','needs_input')),
 safe_code TEXT NOT NULL,
 parts TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(parts) AND json_type(parts) = 'array'),
 PRIMARY KEY (s,run,revision,ordinal),
 FOREIGN KEY (s,run) REFERENCES runs(s,id) ON DELETE CASCADE
);
CREATE TRIGGER IF NOT EXISTS clear_excluded_goals AFTER UPDATE OF excluded ON events
 WHEN NEW.excluded AND NOT OLD.excluded BEGIN
 DELETE FROM goal_results WHERE s=NEW.s AND run IN (
   SELECT id FROM runs WHERE s=NEW.s AND event=NEW.key
   UNION SELECT run FROM amendments WHERE s=NEW.s AND event=NEW.key
 );
END;
CREATE TRIGGER IF NOT EXISTS clear_related_goals AFTER UPDATE OF excluded ON events
 WHEN NEW.excluded AND NOT OLD.excluded BEGIN
 DELETE FROM goal_results WHERE s=NEW.s AND run IN (
   SELECT run FROM bound_inputs WHERE s=NEW.s AND source=NEW.key
   UNION SELECT run FROM fragments WHERE s=NEW.s AND event=NEW.key
 );
END;
CREATE TABLE IF NOT EXISTS schedule_views(
 s TEXT NOT NULL, run TEXT NOT NULL, position INTEGER NOT NULL, ref TEXT NOT NULL,
 PRIMARY KEY(s,run,position), FOREIGN KEY(s,run) REFERENCES runs(s,id)
);
CREATE TABLE IF NOT EXISTS schedule_inputs(
 s TEXT NOT NULL, run TEXT NOT NULL, action TEXT NOT NULL, selection TEXT NOT NULL,
 PRIMARY KEY(s,run), FOREIGN KEY(s,run) REFERENCES runs(s,id)
);
CREATE TRIGGER IF NOT EXISTS clear_schedule_input AFTER UPDATE OF state,revision ON runs
 WHEN NEW.state NOT IN ('queued','running') OR OLD.revision!=NEW.revision BEGIN
 DELETE FROM schedule_inputs WHERE s=NEW.s AND run=NEW.id;
END;
""" + RECEIPTS + """
CREATE TABLE IF NOT EXISTS schedule_prompts(
 s TEXT NOT NULL, actor TEXT NOT NULL, question TEXT NOT NULL, expires INTEGER NOT NULL, answer TEXT,
 PRIMARY KEY(s,actor), FOREIGN KEY(s,question) REFERENCES runs(s,id),
 FOREIGN KEY(s,answer) REFERENCES runs(s,id)
);
CREATE TRIGGER IF NOT EXISTS close_schedule_prompt AFTER UPDATE OF state,revision ON runs
 WHEN NEW.state NOT IN ('queued','running') OR OLD.revision!=NEW.revision BEGIN
 DELETE FROM schedule_prompts WHERE s=NEW.s AND actor=NEW.actor AND answer=NEW.id;
END;
CREATE TABLE IF NOT EXISTS external_attempts(
 s TEXT NOT NULL, run TEXT NOT NULL, revision INTEGER NOT NULL, op TEXT NOT NULL, attempt INTEGER NOT NULL,
 provider TEXT NOT NULL, day INTEGER NOT NULL, started INTEGER NOT NULL, code TEXT NOT NULL, resume INTEGER NOT NULL,
 PRIMARY KEY(s,run,revision,op,attempt), FOREIGN KEY(s,run) REFERENCES runs(s,id)
);
CREATE INDEX IF NOT EXISTS external_daily ON external_attempts(provider,day,s);
CREATE INDEX IF NOT EXISTS external_cooldown ON external_attempts(provider,resume) WHERE resume>0;
CREATE TABLE IF NOT EXISTS read_cursors(
 s TEXT NOT NULL, run TEXT NOT NULL, revision INTEGER NOT NULL, ref TEXT NOT NULL, provider TEXT NOT NULL,
 target TEXT NOT NULL, query_key TEXT NOT NULL, page INTEGER NOT NULL, token TEXT NOT NULL,
 PRIMARY KEY(s,run,revision,ref), UNIQUE(s,run,revision,provider,query_key,token),
 FOREIGN KEY(s,run) REFERENCES runs(s,id)
);
CREATE TRIGGER IF NOT EXISTS clear_public_cursors AFTER UPDATE OF state,revision ON runs
 WHEN NEW.state NOT IN ('queued','running') OR OLD.revision!=NEW.revision BEGIN
 DELETE FROM read_cursors WHERE s=NEW.s AND run=NEW.id;
END;
CREATE TRIGGER IF NOT EXISTS clear_read_state AFTER UPDATE OF state,revision ON runs
 WHEN NEW.state NOT IN ('queued','running') OR OLD.revision!=NEW.revision BEGIN
 UPDATE read_runs SET checkpoint=NULL,lane='chat' WHERE s=NEW.s AND run=NEW.id;
END;
CREATE TABLE IF NOT EXISTS artifacts(
 s TEXT NOT NULL, id TEXT NOT NULL, run TEXT NOT NULL, revision INTEGER NOT NULL,
 source TEXT NOT NULL, ordinal INTEGER NOT NULL, original TEXT NOT NULL, preview TEXT NOT NULL,
 sha TEXT NOT NULL, mime TEXT NOT NULL, size INTEGER NOT NULL, expires INTEGER NOT NULL,
 PRIMARY KEY(s,id), FOREIGN KEY(s,run) REFERENCES runs(s,id)
);
CREATE INDEX IF NOT EXISTS artifact_expiry ON artifacts(expires);
CREATE TABLE IF NOT EXISTS rendered_assets(
 s TEXT NOT NULL, asset TEXT NOT NULL, kind TEXT NOT NULL, spec_digest TEXT NOT NULL, preview_sha TEXT NOT NULL,
 previewed INTEGER NOT NULL DEFAULT 0, submitted INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(s,asset), FOREIGN KEY(s,asset) REFERENCES artifacts(s,id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS media_reads(
 s TEXT NOT NULL, run TEXT NOT NULL, target TEXT NOT NULL, reserved INTEGER NOT NULL,
 PRIMARY KEY(s,run,target), FOREIGN KEY(s,run) REFERENCES runs(s,id)
);
CREATE TABLE IF NOT EXISTS read_handles(
 s TEXT NOT NULL, run TEXT NOT NULL, revision INTEGER NOT NULL, handle TEXT NOT NULL,
 asset TEXT NOT NULL, selected INTEGER, PRIMARY KEY(s,run,revision,handle), UNIQUE(s,run,revision,asset),
 FOREIGN KEY(s,run) REFERENCES runs(s,id), FOREIGN KEY(s,asset) REFERENCES artifacts(s,id)
);
CREATE TABLE IF NOT EXISTS presentations(
 s TEXT NOT NULL, item TEXT NOT NULL, position INTEGER NOT NULL, asset TEXT NOT NULL, sha TEXT NOT NULL,
 PRIMARY KEY(s,item,position), FOREIGN KEY(s,item) REFERENCES outbox(s,id),
 FOREIGN KEY(s,asset) REFERENCES artifacts(s,id)
);
CREATE TRIGGER IF NOT EXISTS release_read_handles AFTER UPDATE OF state,revision ON runs
 WHEN NEW.state NOT IN ('queued','running') OR OLD.revision!=NEW.revision BEGIN
 DELETE FROM read_handles WHERE s=NEW.s AND run=NEW.id;
END;
-- Keep the reservation until the next durable observation, even after billing is settled.
CREATE TABLE IF NOT EXISTS pending_exchanges(
 s TEXT NOT NULL, run TEXT NOT NULL, revision INTEGER NOT NULL, ticket INTEGER NOT NULL REFERENCES model_usage,
 PRIMARY KEY(s,run,revision), FOREIGN KEY(s,run) REFERENCES read_runs(s,run)
);
CREATE TRIGGER IF NOT EXISTS clear_pending_exchanges AFTER UPDATE OF state,revision ON runs
 WHEN NEW.state NOT IN ('queued','running') OR OLD.revision!=NEW.revision BEGIN
 DELETE FROM pending_exchanges WHERE s=NEW.s AND run=NEW.id;
END;
"""

def upgrade_receipts(db):
    if not any(r["name"] == "generation" for r in db.execute("PRAGMA table_info(schedule_prompts)")):
        db.execute("ALTER TABLE schedule_prompts ADD COLUMN generation TEXT")
    if not any(r["name"] == "job" and r["pk"] for r in db.execute("PRAGMA table_info(schedule_receipts)")):
        db.execute("ALTER TABLE schedule_receipts RENAME TO old_receipts")
        db.execute("DROP INDEX active_schedule_receipt")
        for stmt in RECEIPTS.split(";"):
            if stmt.strip():
                db.execute(stmt)
        db.execute("INSERT INTO schedule_receipts SELECT * FROM old_receipts")
        db.execute("DROP TABLE old_receipts")
