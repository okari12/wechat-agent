"""No text is copied here. A missing grant always means private, including pre-upgrade runs."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS assistant_parts(
 s TEXT NOT NULL, item TEXT NOT NULL, run TEXT NOT NULL, revision INTEGER NOT NULL,
 acknowledged INTEGER, through_seq INTEGER, linked INTEGER NOT NULL DEFAULT 0,
 withdrawn INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(s,item),
 FOREIGN KEY(s,item) REFERENCES outbox(s,id) ON DELETE CASCADE,
 FOREIGN KEY(s,run) REFERENCES runs(s,id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS assistant_timeline ON assistant_parts(s,acknowledged DESC)
 WHERE withdrawn=0 AND acknowledged IS NOT NULL;
CREATE TABLE IF NOT EXISTS restricted_runs(
 s TEXT NOT NULL, run TEXT NOT NULL, PRIMARY KEY(s,run),
 FOREIGN KEY(s,run) REFERENCES runs(s,id) ON DELETE CASCADE
);
"""

# Install only after the memory migration has finished replacing the old table.
PRIVATE_NOTE_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS private_note_used AFTER INSERT ON memory_uses
 WHEN EXISTS(SELECT 1 FROM memory_entries WHERE s=NEW.s AND id=NEW.entry
             AND revision=NEW.version AND subject_wxid IS NOT NULL) BEGIN
 INSERT OR IGNORE INTO restricted_runs VALUES(NEW.s,NEW.run);
END;
"""
