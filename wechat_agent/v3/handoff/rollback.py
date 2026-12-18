"""Construct an inert V2 review database from a bound V2 source and a frozen V3 snapshot."""

import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from wechat_agent.storage.db import SCHEMA_SQL

from .. import backup
from ..contracts import Rejected, Scope
from . import device_log, return_dispatch, return_history
from .review import Review
from .source import binding, snapshot

RETURN_ID = 0x57585232
_SCHEMA = """
CREATE TABLE handoff_parent(seal TEXT PRIMARY KEY);
CREATE TABLE handoff_events(scope_id TEXT,platform_key TEXT,event_id TEXT,added INTEGER,
 PRIMARY KEY(scope_id,platform_key), UNIQUE(event_id));
CREATE TABLE handoff_images(scope_id TEXT,event_id TEXT,ordinal INTEGER,part TEXT,sha TEXT,state TEXT,
 PRIMARY KEY(scope_id,event_id,ordinal));
CREATE TABLE handoff_deliveries(scope_id TEXT,origin TEXT,command TEXT,attempt TEXT,job TEXT,
 occurrence INTEGER,phase TEXT,kind TEXT,asset TEXT,PRIMARY KEY(scope_id,origin,command));
CREATE TABLE handoff_attempts(scope_id TEXT,item TEXT,attempt TEXT,number INTEGER,claimed INTEGER,
 begun INTEGER,result TEXT,PRIMARY KEY(scope_id,attempt));
CREATE TABLE handoff_receipts(scope_id TEXT,item TEXT,attempt TEXT,result TEXT,received INTEGER,
 PRIMARY KEY(scope_id,attempt,result));
CREATE TABLE handoff_work(scope_id TEXT,run TEXT,job TEXT,occurrence INTEGER,prior TEXT,PRIMARY KEY(scope_id,run));
CREATE TABLE handoff_jobs(scope_id TEXT,job TEXT,legacy_id INTEGER,revision INTEGER,next_at INTEGER,
 owner TEXT,content TEXT,rule TEXT,state TEXT,reason TEXT,PRIMARY KEY(scope_id,job));
"""


def _write(old, db, out, seal, origins):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='migration_header'").fetchone():
        raise Rejected("missing_binding")
    out.execute("PRAGMA foreign_keys=ON")
    out.executescript(SCHEMA_SQL + _SCHEMA)
    out.execute(f"PRAGMA application_id={RETURN_ID}")
    out.execute("INSERT INTO handoff_parent VALUES(?)", (seal,))
    reviews = []
    revoked = 0
    for row in db.execute("SELECT c.*,h.legacy,h.cutoff FROM scopes c LEFT JOIN migration_header h ON c.s=h.s"):
        scope = Scope(row["account"], row["kind"], row["peer"])
        t = Review(old, db, scope, row["cutoff"], out)
        if scope.key != row["s"] or row["legacy"] != t.old:
            raise Rejected("invalid_binding")
        reviews.append(t)
        revoked += return_history.existing(t, binding(old, scope))
        return_dispatch.transfer(t)
    if not reviews:
        raise Rejected("missing_binding")
    native = device_log.bind(reviews, origins)
    # Allocate new autoincrement IDs only after all original scopes have been copied.
    for t in reviews:
        return_dispatch.jobs(t)
    added = sum(return_history.additions(t) for t in reviews)
    if out.execute("PRAGMA foreign_key_check").fetchone():
        raise Rejected("invalid_return")
    counts = dict.fromkeys(("confirmed", "uncertain", "not_started", "closed"), 0)
    counts.update(out.execute("SELECT phase,count(*) FROM handoff_deliveries GROUP BY phase"))
    return {"new_events": added, "native_events": native, "revoked": revoked, "scopes": len(reviews), **counts}


@contextmanager
def inspect(root, *, expected):
    root = Path(root)
    path = root / backup.DATABASE
    if (
        root.is_symlink()
        or any(os.path.lexists(str(path) + suffix) for suffix in ("-journal", "-shm", "-wal"))
        or backup._stream(path) != expected
    ):
        raise Rejected("return_mismatch")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        if (
            db.execute("PRAGMA application_id").fetchone()[0] != RETURN_ID
            or db.execute("PRAGMA integrity_check").fetchone() != ("ok",)
            or db.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise Rejected("invalid_return")
        db.row_factory = sqlite3.Row
        yield db


def reconcile(source, frozen, target, *, expected, origins=None):
    with backup._stage(target) as work:
        path = work / backup.DATABASE
        with backup.inspect(frozen, expected=expected) as db, snapshot(source) as old:
            db.row_factory = sqlite3.Row
            with closing(sqlite3.connect(path)) as out, out:
                counts = _write(old, db, out, expected, origins)
        seal = backup._stream(path)
        with inspect(work, expected=seal):
            return {"seal": seal, **counts}
