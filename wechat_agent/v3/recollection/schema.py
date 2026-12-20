"""No vector data or queue until a group explicitly enables a local projection."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS text_index_policy(
 s TEXT PRIMARY KEY REFERENCES scopes, mode TEXT NOT NULL CHECK(mode IN ('off','new','all')),
 generation TEXT NOT NULL, since_seq INTEGER NOT NULL, version TEXT NOT NULL, through_seq INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS text_vectors(
 s TEXT NOT NULL REFERENCES scopes, seq INTEGER PRIMARY KEY REFERENCES events(seq) ON DELETE CASCADE,
 version TEXT NOT NULL, source_digest TEXT NOT NULL, vector BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS text_vector_scope ON text_vectors(s,version,seq);
CREATE TRIGGER IF NOT EXISTS purge_text_vector AFTER UPDATE OF excluded,request,body,actor,category ON events
 BEGIN DELETE FROM text_vectors WHERE seq=OLD.seq; END;
CREATE TRIGGER IF NOT EXISTS purge_text_policy AFTER UPDATE OF mode ON text_index_policy
 WHEN NEW.mode!=OLD.mode BEGIN DELETE FROM text_vectors WHERE s=OLD.s; END;
CREATE TRIGGER IF NOT EXISTS purge_text_on_disable AFTER UPDATE OF enabled ON scopes
 WHEN NOT NEW.enabled BEGIN
 UPDATE text_index_policy SET mode='off',version='',through_seq=0 WHERE s=NEW.s;
 END;
CREATE TRIGGER IF NOT EXISTS purge_text_on_archive_disable AFTER INSERT ON features
 WHEN NEW.name='archive' AND NOT NEW.enabled BEGIN
 UPDATE text_index_policy SET mode='off',version='',through_seq=0 WHERE s=NEW.s;
 END;
"""
