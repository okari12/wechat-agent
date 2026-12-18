"""Read one legacy WAL snapshot. Never bootstrap V2 or start its queue."""

from __future__ import annotations

import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .. import backup
from ..contracts import Rejected, Scope, digest


@contextmanager
def snapshot(path):
    path = Path(path)
    backup._regular(path)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if (
            db.execute("PRAGMA application_id").fetchone()[0] != 0
            or db.execute("PRAGMA integrity_check").fetchone() != ("ok",)
            or db.execute("PRAGMA foreign_key_check").fetchone()
            or not db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='normalized_messages'"
            ).fetchone()
        ):
            raise Rejected("invalid_legacy_source")
        db.row_factory = sqlite3.Row
        yield db


def binding(db, scope):
    old = scope.kind + ":" + scope.peer
    row = db.execute(
        "SELECT * FROM scopes WHERE scope_id=? AND scope_type=? AND conversation_id=?", (old, scope.kind, scope.peer)
    ).fetchone()
    accounts = db.execute(
        "SELECT account_id FROM normalized_messages WHERE scope_id=? UNION "
        "SELECT account_id FROM inbound_events WHERE scope_id=? UNION "
        "SELECT account_id FROM outbound_commands JOIN outbound_senders USING(command_id) WHERE conversation_id=?",
        (old, old, scope.peer),
    )
    if not row or {r[0] for r in accounts if r[0]} != {scope.account}:
        raise Rejected("invalid_binding")
    return row


def initialize(db):
    db.execute(
        "CREATE TABLE migration_sources("
        "s TEXT NOT NULL REFERENCES scopes, source_table TEXT NOT NULL, source_key TEXT NOT NULL,"
        "new_id TEXT NOT NULL, digest TEXT NOT NULL, outcome TEXT NOT NULL,"
        "PRIMARY KEY(s,source_table,source_key)) WITHOUT ROWID"
    )
    db.execute(
        "CREATE TABLE migration_dispatch(s TEXT NOT NULL REFERENCES scopes, command TEXT NOT NULL,"
        "attempt TEXT NOT NULL, job TEXT NOT NULL, phase TEXT NOT NULL, attempts INTEGER NOT NULL,"
        "started INTEGER NOT NULL, created REAL NOT NULL, updated REAL NOT NULL, proof TEXT NOT NULL,"
        "PRIMARY KEY(s,command))"
    )
    db.execute("CREATE INDEX migration_reverse ON migration_sources(s,new_id,source_table)")
    db.execute(
        "CREATE TABLE migration_header(s TEXT PRIMARY KEY REFERENCES scopes, legacy TEXT UNIQUE,"
        "cutoff INTEGER NOT NULL)"
    )


@dataclass(frozen=True)
class Transfer:
    source: sqlite3.Connection
    db: sqlite3.Connection
    scope: Scope
    now: int

    @property
    def old(self):
        return self.scope.kind + ":" + self.scope.peer

    @property
    def s(self):
        return self.scope.key

    def records(self, table):
        return self.source.execute(f"SELECT * FROM {table} WHERE scope_id=?", (self.old,))

    def note(self, table, key, row, new_id="", outcome="imported"):
        self.db.execute(
            "INSERT INTO migration_sources VALUES(?,?,?,?,?,?)",
            (self.s, table, str(key), str(new_id), digest(dict(row)), outcome),
        )

    def event(self, eid):
        return self.db.execute(
            "SELECT e.* FROM migration_sources m JOIN events e ON e.s=m.s AND e.key=m.new_id "
            "WHERE m.s=? AND m.source_table IN ('normalized_messages','group_messages','inbound_events') AND m.source_key=?",
            (self.s, eid),
        ).fetchone()
