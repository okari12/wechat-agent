"""Internal projection into a fresh, inert V2 schema, scoped by the sealed handoff."""

import sqlite3
from dataclasses import dataclass, field

from ..contracts import Rejected, digest
from .source import Transfer


@dataclass(frozen=True)
class Review(Transfer):
    out: sqlite3.Connection
    columns: dict = field(default_factory=dict)
    origins: dict = field(default_factory=dict)

    def mapping(self, table, key):
        return self.db.execute(
            "SELECT new_id,digest,outcome FROM migration_sources WHERE s=? AND source_table=? AND source_key=?",
            (self.s, table, str(key)),
        ).fetchone()

    def checked(self, table, key, row):
        mapping = self.mapping(table, key)
        if not mapping or mapping["digest"] != digest(dict(row)):
            raise Rejected("legacy_diverged")
        return mapping

    def verified(self, table, field):
        count = 0
        for row in self.records(table):
            count += 1
            yield row, self.checked(table, row[field], row)
        expected = self.db.execute(
            "SELECT count(*) FROM migration_sources WHERE s=? AND source_table=?", (self.s, table)
        ).fetchone()[0]
        if count != expected:
            raise Rejected("legacy_diverged")

    def copy(self, table, row, **updates):
        # Only use column names from the trusted destination schema.
        if table not in self.columns:
            self.columns[table] = tuple(c[1] for c in self.out.execute(f"PRAGMA table_info({table})"))
        fields = self.columns[table]
        values = dict(row, **updates)
        columns = ",".join(fields)
        slots = ",".join("?" for _ in fields)
        self.out.execute(f"INSERT INTO {table}({columns}) VALUES({slots})", [values[k] for k in fields])

    def visible(self, key):
        return self.db.execute("SELECT 1 FROM events WHERE s=? AND key=? AND NOT excluded", (self.s, key)).fetchone()
