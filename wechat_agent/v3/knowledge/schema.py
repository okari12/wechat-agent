"""Only entries carrying a checked type, span and source may be used by the native agent."""

# Apply the same source cut to original text, reaction windows, identity hints and vectors.
PUBLISHED = (
    "AND NOT EXISTS (SELECT 1 FROM conversation_resets c WHERE c.s={e}.s "
    "AND c.actor={e}.actor AND c.through_seq>={e}.seq) "
    "AND NOT EXISTS (SELECT 1 FROM topic_omissions t WHERE t.s={e}.s AND t.seq={e}.seq) "
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS verified_notes(
 s TEXT NOT NULL, entry TEXT NOT NULL, revision INTEGER NOT NULL, reference TEXT NOT NULL,
 slot TEXT NOT NULL CHECK(slot IN ('length','order','address','likes','avoids','plan','joke','decision','fact','video_delivery')),
 PRIMARY KEY(s,entry,revision), UNIQUE(s,reference),
 FOREIGN KEY(s,entry,revision) REFERENCES memory_entries(s,id,revision) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS verified_slots ON verified_notes(s,slot);
CREATE TABLE IF NOT EXISTS memory_spans(
 s TEXT NOT NULL, entry TEXT NOT NULL, revision INTEGER NOT NULL,
 source TEXT NOT NULL, start INTEGER NOT NULL CHECK(start>=0), stop INTEGER NOT NULL CHECK(stop>start),
 fingerprint TEXT NOT NULL,
 PRIMARY KEY(s,entry,revision,source,start),
 FOREIGN KEY(s,entry,revision) REFERENCES verified_notes(s,entry,revision) ON DELETE CASCADE,
 FOREIGN KEY(s,source) REFERENCES events(s,key)
);
CREATE INDEX IF NOT EXISTS memory_span_by_event ON memory_spans(s,source);
CREATE TABLE IF NOT EXISTS memory_uses(
 s TEXT NOT NULL, run TEXT NOT NULL, revision INTEGER NOT NULL, entry TEXT NOT NULL, version INTEGER NOT NULL,
 PRIMARY KEY(s,run,revision,entry,version),
 FOREIGN KEY(s,run) REFERENCES runs(s,id) ON DELETE CASCADE,
 FOREIGN KEY(s,entry,version) REFERENCES verified_notes(s,entry,revision) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS memory_uses_by_entry ON memory_uses(s,entry,version);
CREATE TABLE IF NOT EXISTS memory_lookups(
 s TEXT NOT NULL, run TEXT NOT NULL, revision INTEGER NOT NULL,
 PRIMARY KEY(s,run,revision), FOREIGN KEY(s,run) REFERENCES runs(s,id) ON DELETE CASCADE
);

-- Literal source references and tentative discourse roles, never another copy of member text.
CREATE TABLE IF NOT EXISTS topic_sources(
 s TEXT NOT NULL, seq INTEGER NOT NULL REFERENCES events(seq) ON DELETE CASCADE,
 stage TEXT NOT NULL DEFAULT 'pending' CHECK(stage IN
    ('pending','proposal','change','statement','withdrawal','context','banter')),
 PRIMARY KEY(s,seq)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS topic_pending ON topic_sources(s,seq) WHERE stage='pending';
CREATE TABLE IF NOT EXISTS topic_links(
 s TEXT NOT NULL, child INTEGER NOT NULL, parent INTEGER NOT NULL,
 PRIMARY KEY(s,child,parent), CHECK(child!=parent),
 FOREIGN KEY(s,child) REFERENCES topic_sources(s,seq) ON DELETE CASCADE,
 FOREIGN KEY(s,parent) REFERENCES topic_sources(s,seq) ON DELETE CASCADE
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS topic_parents ON topic_links(s,parent,child);

-- One row per immutable testimony. Steps contain offsets in its redacted original, never prose.
CREATE TABLE IF NOT EXISTS topic_steps(
 s TEXT NOT NULL, seq INTEGER NOT NULL, source_event_id TEXT NOT NULL, actor TEXT NOT NULL,
 version TEXT NOT NULL, steps TEXT NOT NULL, indexed INTEGER NOT NULL CHECK(indexed IN (0,1)),
 PRIMARY KEY(s,seq), UNIQUE(s,source_event_id),
 FOREIGN KEY(s,seq) REFERENCES topic_sources(s,seq) ON DELETE CASCADE,
 FOREIGN KEY(s,source_event_id) REFERENCES events(s,key) ON DELETE CASCADE
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS topic_omissions(
 s TEXT NOT NULL, seq INTEGER NOT NULL REFERENCES events(seq) ON DELETE CASCADE, PRIMARY KEY(s,seq)
) WITHOUT ROWID;
CREATE TRIGGER IF NOT EXISTS topic_omit AFTER INSERT ON topic_omissions BEGIN
 DELETE FROM topic_sources WHERE s=NEW.s AND seq=NEW.seq;
 DELETE FROM text_vectors WHERE s=NEW.s AND seq=NEW.seq;
END;
CREATE TRIGGER IF NOT EXISTS expire_topic_identity AFTER UPDATE OF digest,at,origin,kind,reply_to,author ON events
 BEGIN DELETE FROM topic_sources WHERE s=OLD.s AND seq=OLD.seq; END;
CREATE TRIGGER IF NOT EXISTS expire_topic_on_reset AFTER INSERT ON conversation_resets
 BEGIN DELETE FROM topic_sources WHERE s=NEW.s AND seq IN (
 SELECT seq FROM events WHERE s=NEW.s AND actor=NEW.actor AND seq<=NEW.through_seq); END;
CREATE TRIGGER IF NOT EXISTS advance_topic_reset AFTER UPDATE OF through_seq ON conversation_resets
 BEGIN DELETE FROM topic_sources WHERE s=NEW.s AND seq IN (
 SELECT seq FROM events WHERE s=NEW.s AND actor=NEW.actor AND seq<=NEW.through_seq); END;
CREATE TRIGGER IF NOT EXISTS topic_intake AFTER INSERT ON events
 WHEN NEW.kind='text' AND NEW.category='text' AND NEW.origin='live'
  AND NOT NEW.request AND NOT NEW.excluded
  AND EXISTS(SELECT 1 FROM features f JOIN scopes c ON f.s=c.s
   WHERE f.s=NEW.s AND f.name='grounded_memory' AND f.enabled AND c.kind='group' AND c.enabled)
  AND NOT EXISTS(SELECT 1 FROM features f WHERE f.s=NEW.s AND f.name IN ('memory','archive') AND NOT f.enabled)
 BEGIN INSERT OR IGNORE INTO topic_sources(s,seq) VALUES(NEW.s,NEW.seq); END;
CREATE TRIGGER IF NOT EXISTS expire_topic_node AFTER UPDATE OF excluded,request,body,actor,category ON events
 BEGIN DELETE FROM topic_sources WHERE s=OLD.s AND seq=OLD.seq; END;
CREATE TRIGGER IF NOT EXISTS expire_topic_feature AFTER INSERT ON features
 WHEN NOT NEW.enabled AND NEW.name IN ('grounded_memory','memory','archive')
 BEGIN DELETE FROM topic_sources WHERE s=NEW.s; END;
CREATE TRIGGER IF NOT EXISTS update_topic_feature AFTER UPDATE OF enabled ON features
 WHEN NOT NEW.enabled AND NEW.name IN ('grounded_memory','memory','archive')
 BEGIN DELETE FROM topic_sources WHERE s=NEW.s; END;
CREATE TRIGGER IF NOT EXISTS expire_topic_scope AFTER UPDATE OF enabled ON scopes WHEN NOT NEW.enabled
 BEGIN DELETE FROM topic_sources WHERE s=NEW.s; END;
"""


def install_topics(db):
    """Upgrade only already-authorized nodes. SQLite builds without FTS still support raw recall."""
    if not db.execute("SELECT 1 FROM pragma_module_list WHERE name='fts5'").fetchone():
        return
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='topic_fts'").fetchone():
        db.execute("CREATE VIRTUAL TABLE topic_fts USING fts5(s UNINDEXED, terms, detail=none, columnsize=0)")
        # Older installations queued these nodes before author resets invalidated the projection.
        db.execute("DELETE FROM topic_sources WHERE seq IN (SELECT e.seq FROM conversation_resets c "
                   "JOIN events e ON e.s=c.s AND e.actor=c.actor AND e.seq<=c.through_seq)")
        db.execute("UPDATE topic_steps SET indexed=0")
        db.execute("UPDATE topic_sources SET stage='pending'")
    db.execute("""CREATE TRIGGER IF NOT EXISTS expire_topic_postings AFTER DELETE ON topic_sources
                  BEGIN DELETE FROM topic_fts WHERE rowid=OLD.seq AND s=OLD.s; END""")


def valid_at(db, run, now):
    return not db.execute(
        "SELECT 1 FROM memory_uses u LEFT JOIN memory_entries m "
        "ON u.s=m.s AND u.entry=m.id AND u.version=m.revision "
        "WHERE u.s=? AND u.run=? AND u.revision=? "
        "AND (m.id IS NULL OR m.state!='active' OR m.expires_at<=?) LIMIT 1",
        (run["s"], run["id"], run["revision"], now),
    ).fetchone()


def upgrade_slots(db):
    """Widen the old CHECK in one writer transaction, keeping evidence and references intact."""
    definition = db.execute("SELECT sql FROM sqlite_master WHERE name='verified_notes'").fetchone()[0]
    if "'video_delivery'" in definition:
        return
    db.execute("ALTER TABLE memory_uses RENAME TO prior_uses")
    db.execute("DROP INDEX IF EXISTS memory_uses_by_entry")
    db.execute("ALTER TABLE memory_spans RENAME TO prior_spans")
    db.execute("ALTER TABLE verified_notes RENAME TO prior_notes")
    db.execute("DROP INDEX IF EXISTS verified_slots")
    db.execute("DROP INDEX IF EXISTS memory_span_by_event")
    for statement in SCHEMA.partition("CREATE TABLE IF NOT EXISTS memory_lookups")[0].split(";"):
        if statement.strip():
            db.execute(statement)
    db.execute("INSERT INTO verified_notes SELECT * FROM prior_notes")
    db.execute("INSERT INTO memory_spans SELECT * FROM prior_spans")
    db.execute("INSERT INTO memory_uses SELECT * FROM prior_uses")
    db.execute("DROP TABLE prior_uses")
    db.execute("DROP TABLE prior_spans")
    db.execute("DROP TABLE prior_notes")
