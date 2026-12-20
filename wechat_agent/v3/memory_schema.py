"""Additive SQLite reservations for phase 2. No backfill, triggers or index workers."""

MEMORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_identities(
 s TEXT NOT NULL REFERENCES scopes(s), wxid TEXT NOT NULL CHECK(wxid!=''),
 PRIMARY KEY(s,wxid)
);
CREATE TABLE IF NOT EXISTS memory_aliases(
 s TEXT NOT NULL, wxid TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('card','nickname','confirmed')),
 name TEXT NOT NULL CHECK(name!=''), lookup TEXT NOT NULL CHECK(lookup!=''),
 valid_from INTEGER NOT NULL, valid_to INTEGER, source_event_id TEXT,
 PRIMARY KEY(s,wxid,kind,lookup,valid_from),
 FOREIGN KEY(s,wxid) REFERENCES memory_identities(s,wxid),
 FOREIGN KEY(s,source_event_id) REFERENCES events(s,key),
 CHECK(typeof(valid_from)='integer'),
 CHECK(valid_to IS NULL OR (typeof(valid_to)='integer' AND valid_to>valid_from)),
 CHECK(kind!='confirmed' OR source_event_id IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS memory_alias_lookup ON memory_aliases(s,lookup,valid_to);
CREATE UNIQUE INDEX IF NOT EXISTS memory_current_name ON memory_aliases(s,wxid,kind)
 WHERE valid_to IS NULL AND kind IN ('card','nickname');

CREATE TABLE IF NOT EXISTS memory_episodes(
 s TEXT NOT NULL REFERENCES scopes(s), id TEXT NOT NULL, revision INTEGER NOT NULL CHECK(revision>0),
 start_at INTEGER NOT NULL, end_at INTEGER NOT NULL, through_seq INTEGER NOT NULL, summary TEXT NOT NULL,
 PRIMARY KEY(s,id,revision),
 CHECK(typeof(start_at)='integer' AND typeof(end_at)='integer' AND start_at<=end_at)
);
CREATE TABLE IF NOT EXISTS memory_episode_events(
 s TEXT NOT NULL, episode TEXT NOT NULL, revision INTEGER NOT NULL, source_event_id TEXT NOT NULL,
 stage TEXT NOT NULL CHECK(stage IN ('proposal','change','decision','withdrawal','context')),
 PRIMARY KEY(s,episode,revision,source_event_id,stage),
 FOREIGN KEY(s,episode,revision) REFERENCES memory_episodes(s,id,revision),
 FOREIGN KEY(s,source_event_id) REFERENCES events(s,key)
);
CREATE INDEX IF NOT EXISTS memory_episode_origin ON memory_episode_events(s,source_event_id);

-- The original speaker and timestamp come from events.actor and events.at, never from model arguments.
CREATE TABLE IF NOT EXISTS memory_entries(
 s TEXT NOT NULL, id TEXT NOT NULL, revision INTEGER NOT NULL, replaces_revision INTEGER,
 subject_wxid TEXT, episode TEXT, episode_revision INTEGER,
 drawer TEXT NOT NULL CHECK(drawer IN ('fact','meme','tentative')), value TEXT NOT NULL,
 source_event_id TEXT NOT NULL, created_at INTEGER NOT NULL, expires_at INTEGER,
 state TEXT NOT NULL DEFAULT 'active' CHECK(state IN ('active','superseded','retracted','forgotten')),
 PRIMARY KEY(s,id,revision),
 FOREIGN KEY(s,id,replaces_revision) REFERENCES memory_entries(s,id,revision),
 FOREIGN KEY(s,subject_wxid) REFERENCES memory_identities(s,wxid),
 FOREIGN KEY(s,episode,episode_revision) REFERENCES memory_episodes(s,id,revision),
 FOREIGN KEY(s,source_event_id) REFERENCES events(s,key),
 CHECK((revision=1 AND replaces_revision IS NULL) OR
       (revision>1 AND replaces_revision IS NOT NULL AND replaces_revision=revision-1)),
 CHECK((episode IS NULL)=(episode_revision IS NULL)),
 CHECK(subject_wxid IS NOT NULL OR episode IS NOT NULL),
 CHECK(drawer!='tentative' OR expires_at IS NOT NULL),
 CHECK(typeof(created_at)='integer'),
 CHECK(expires_at IS NULL OR (typeof(expires_at)='integer' AND expires_at>created_at))
);
CREATE UNIQUE INDEX IF NOT EXISTS memory_active_entry ON memory_entries(s,id) WHERE state='active';
CREATE INDEX IF NOT EXISTS memory_entry_origin ON memory_entries(s,source_event_id);
CREATE TABLE IF NOT EXISTS memory_entry_sources(
 s TEXT NOT NULL, entry TEXT NOT NULL, revision INTEGER NOT NULL, source_event_id TEXT NOT NULL,
 role TEXT NOT NULL CHECK(role IN ('support','context','confirmation','correction')),
 PRIMARY KEY(s,entry,revision,source_event_id,role),
 FOREIGN KEY(s,entry,revision) REFERENCES memory_entries(s,id,revision),
 FOREIGN KEY(s,source_event_id) REFERENCES events(s,key)
);
CREATE INDEX IF NOT EXISTS memory_additional_origin ON memory_entry_sources(s,source_event_id);
"""
