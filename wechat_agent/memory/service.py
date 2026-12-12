"""Strictly Scope-bound memory and history repositories.

Design invariants:
1. Every read/write SQL statement is physically bound to `self.scope.scope_id`.
2. `scope_id` (where visible) is strictly separated from `subject_id` (who/what it describes).
3. `/forget <id>` atomically deletes the item AND advances `scopes.context_version` in one
   SQLite transaction so prior conversation turns cannot re-introduce deleted facts.
4. `ScopedHistory` always loads and truncates whole turns (user + tool_calls + tool results +
   assistant) so orphaned tool messages can never reach the LLM API.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Sequence

from wechat_agent.storage.db import Database
from wechat_agent.types import MemoryCategory, MemoryItem, Scope, StoredTurn


def _row_to_memory(row: sqlite3.Row) -> MemoryItem:
    return MemoryItem(
        id=int(row["id"]),
        scope_id=str(row["scope_id"]),
        subject_id=str(row["subject_id"]),
        category=row["category"],
        content=str(row["content"]),
        importance=int(row["importance"]),
        pinned=bool(row["pinned"]),
        source_event_id=row["source_event_id"],
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
    )


class ScopedMemory:
    """Memory facade permanently bound to a single `Scope`."""

    def __init__(self, db: Database, scope: Scope) -> None:
        self._db = db
        self.scope = scope

    @property
    def scope_id(self) -> str:
        return self.scope.scope_id

    def add(
        self,
        content: str,
        *,
        subject_id: str,
        category: MemoryCategory,
        importance: int = 2,
        pinned: bool = False,
        source_event_id: str | None = None,
    ) -> MemoryItem:
        clean = content.strip()
        if not clean:
            raise ValueError("memory content must not be empty")
        now = time.time()
        with self._db.transaction() as conn:
            if source_event_id:
                tomb = conn.execute(
                    "SELECT 1 FROM forgotten_sources WHERE scope_id = ? AND source_event_id = ?",
                    (self.scope_id, source_event_id),
                ).fetchone()
                if tomb is not None:
                    raise ValueError("source_event_forgotten")
            # Exact-content dedupe within the same (scope_id, subject_id, category)
            existing = conn.execute(
                """
                SELECT * FROM memory_items
                WHERE scope_id = ? AND subject_id = ? AND category = ? AND content = ?
                LIMIT 1
                """,
                (self.scope_id, subject_id, category, clean),
            ).fetchone()
            if existing is not None:
                conn.execute(
                    """
                    UPDATE memory_items
                    SET importance = MAX(importance, ?),
                        pinned = MAX(pinned, ?),
                        updated_at = ?
                    WHERE id = ? AND scope_id = ?
                    """,
                    (importance, 1 if pinned else 0, now, int(existing["id"]), self.scope_id),
                )
                row = conn.execute(
                    "SELECT * FROM memory_items WHERE id = ? AND scope_id = ?",
                    (int(existing["id"]), self.scope_id),
                ).fetchone()
                return _row_to_memory(row)

            cur = conn.execute(
                """
                INSERT INTO memory_items
                    (scope_id, subject_id, category, content, importance, pinned, source_event_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.scope_id,
                    subject_id,
                    category,
                    clean,
                    importance,
                    1 if pinned else 0,
                    source_event_id,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM memory_items WHERE id = ? AND scope_id = ?",
                (cur.lastrowid, self.scope_id),
            ).fetchone()
            return _row_to_memory(row)

    def list_items(
        self,
        *,
        subject_id: str | None = None,
        category: MemoryCategory | None = None,
        limit: int = 30,
    ) -> list[MemoryItem]:
        clauses = ["scope_id = ?"]
        params: list[Any] = [self.scope_id]
        if subject_id is not None:
            clauses.append("subject_id = ?")
            params.append(subject_id)
        if category is not None:
            clauses.append("category = ?")
            params.append(category)
        params.append(max(1, int(limit)))
        sql = (
            "SELECT * FROM memory_items WHERE "
            + " AND ".join(clauses)
            + " ORDER BY pinned DESC, importance DESC, updated_at DESC, id DESC LIMIT ?"
        )
        with self._db.read() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_memory(r) for r in rows]

    def forget(self, memory_id: int) -> tuple[bool, int]:
        """Atomically delete memory item in this scope, record source tombstone, and advance context_version."""
        now = time.time()
        with self._db.transaction() as conn:
            existing = conn.execute(
                "SELECT source_event_id FROM memory_items WHERE id = ? AND scope_id = ?",
                (int(memory_id), self.scope_id),
            ).fetchone()
            cur = conn.execute(
                "DELETE FROM memory_items WHERE id = ? AND scope_id = ?",
                (int(memory_id), self.scope_id),
            )
            if cur.rowcount <= 0:
                row = conn.execute(
                    "SELECT context_version FROM scopes WHERE scope_id = ?",
                    (self.scope_id,),
                ).fetchone()
                return False, int(row["context_version"]) if row else self.scope.context_version

            if existing is not None and existing["source_event_id"]:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO forgotten_sources (scope_id, source_event_id, forgotten_at)
                    VALUES (?, ?, ?)
                    """,
                    (self.scope_id, str(existing["source_event_id"]), now),
                )

            conn.execute(
                """
                UPDATE scopes
                SET context_version = context_version + 1, updated_at = ?
                WHERE scope_id = ?
                """,
                (now, self.scope_id),
            )
            row = conn.execute(
                "SELECT context_version FROM scopes WHERE scope_id = ?",
                (self.scope_id,),
            ).fetchone()
            new_ver = int(row["context_version"]) if row else self.scope.context_version + 1
            return True, new_ver

    def bump_context_version(self) -> int:
        """Start a fresh conversation window while keeping all long-term memories."""
        now = time.time()
        with self._db.transaction() as conn:
            conn.execute(
                """
                UPDATE scopes
                SET context_version = context_version + 1, updated_at = ?
                WHERE scope_id = ?
                """,
                (now, self.scope_id),
            )
            row = conn.execute(
                "SELECT context_version FROM scopes WHERE scope_id = ?",
                (self.scope_id,),
            ).fetchone()
            return int(row["context_version"]) if row else self.scope.context_version + 1

    def record_member(self, user_id: str, display_name: str) -> None:
        if not user_id:
            return
        now = time.time()
        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO known_members (scope_id, user_id, display_name, last_seen_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(scope_id, user_id) DO UPDATE SET
                    display_name = excluded.display_name,
                    last_seen_at = excluded.last_seen_at
                """,
                (self.scope_id, user_id, display_name or user_id, now),
            )

    def resolve_member(self, query: str) -> tuple[tuple[str, str] | None, list[tuple[str, str]]]:
        """Resolve a member strictly inside this scope.

        Returns `(unique_match, candidates)` where each tuple is `(user_id, display_name)`.
        If multiple members share a nickname, returns `(None, candidates)` to force disambiguation.
        """
        q = query.strip().lstrip("@")
        if not q:
            return None, []
        with self._db.read() as conn:
            exact_id = conn.execute(
                "SELECT user_id, display_name FROM known_members WHERE scope_id = ? AND user_id = ?",
                (self.scope_id, q),
            ).fetchone()
            if exact_id is not None:
                match = (str(exact_id["user_id"]), str(exact_id["display_name"]))
                return match, [match]

            rows = conn.execute(
                "SELECT user_id, display_name FROM known_members WHERE scope_id = ?",
                (self.scope_id,),
            ).fetchall()

        exact_name = [
            (str(r["user_id"]), str(r["display_name"]))
            for r in rows
            if str(r["display_name"]).lower() == q.lower()
        ]
        if len(exact_name) == 1:
            return exact_name[0], exact_name
        if len(exact_name) > 1:
            return None, exact_name

        partial = [
            (str(r["user_id"]), str(r["display_name"]))
            for r in rows
            if q.lower() in str(r["display_name"]).lower()
        ]
        if len(partial) == 1:
            return partial[0], partial
        return None, partial

    def get_member_name(self, user_id: str) -> str:
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT display_name FROM known_members WHERE scope_id = ? AND user_id = ?",
                (self.scope_id, user_id),
            ).fetchone()
        return str(row["display_name"]) if row else user_id


class ScopedHistory:
    """Whole-turn conversation history bound to `(scope_id, context_version)`."""

    def __init__(self, db: Database, scope: Scope) -> None:
        self._db = db
        self.scope = scope

    def load_recent_turns(self, *, max_turns: int = 12, max_chars: int = 12000) -> list[StoredTurn]:
        """Load recent complete turns, respecting both turn count and char budget."""
        with self._db.read() as conn:
            rows = conn.execute(
                """
                SELECT turn_id, scope_id, context_version, actor_id, actor_name, messages_json, created_at
                FROM turns
                WHERE scope_id = ? AND context_version = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (self.scope.scope_id, self.scope.context_version, max(1, int(max_turns))),
            ).fetchall()

        selected: list[StoredTurn] = []
        used_chars = 0
        for r in rows:
            msgs = json.loads(r["messages_json"])
            turn_chars = sum(len(json.dumps(m, ensure_ascii=False)) for m in msgs)
            if selected and used_chars + turn_chars > max_chars:
                break
            used_chars += turn_chars
            selected.append(
                StoredTurn(
                    turn_id=str(r["turn_id"]),
                    scope_id=str(r["scope_id"]),
                    context_version=int(r["context_version"]),
                    actor_id=str(r["actor_id"]),
                    actor_name=str(r["actor_name"]),
                    messages=tuple(msgs),
                    created_at=float(r["created_at"]),
                )
            )
        selected.reverse()
        return selected

    def load_recent_ambient(
        self,
        *,
        exclude_event_id: str = "",
        limit: int = 15,
    ) -> list[dict[str, Any]]:
        """Load recent group chat messages from Silver, smoothly topping up from legacy `group_messages`."""
        if self.scope.scope_type != "group":
            return []
        fetch_lim = max(1, int(limit))
        with self._db.read() as conn:
            silver_rows = conn.execute(
                """
                SELECT event_id, sender_id, sender_name, content, is_bot,
                       refer_summary, media_id, media_summary, source_time, created_at
                FROM normalized_messages
                WHERE scope_id = ? AND event_id != ?
                ORDER BY source_time DESC, id DESC
                LIMIT ?
                """,
                (self.scope.scope_id, exclude_event_id, fetch_lim),
            ).fetchall()
            items = [dict(r) for r in silver_rows]
            if len(items) < fetch_lim:
                seen_eids = {str(it["event_id"]) for it in items}
                leg_rows = conn.execute(
                    """
                    SELECT event_id, sender_id, sender_name, content, is_bot, created_at
                    FROM group_messages
                    WHERE scope_id = ? AND event_id != ?
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                    """,
                    (self.scope.scope_id, exclude_event_id, fetch_lim),
                ).fetchall()
                for lr in leg_rows:
                    eid = str(lr["event_id"])
                    if eid not in seen_eids:
                        d = dict(lr)
                        d["source_time"] = d["created_at"]
                        items.append(d)
                        seen_eids.add(eid)
        items.sort(key=lambda r: float(r.get("source_time") or r.get("created_at") or 0.0))
        return items[-fetch_lim:]

    def append_turn_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        turn_id: str,
        actor_id: str,
        actor_name: str,
        messages: Sequence[dict[str, Any]],
        expected_context_version: int,
    ) -> bool:
        """Persist one atomic turn inside an existing transaction if context_version still matches."""
        row = conn.execute(
            "SELECT context_version FROM scopes WHERE scope_id = ?",
            (self.scope.scope_id,),
        ).fetchone()
        if row is not None and int(row["context_version"]) != expected_context_version:
            # A concurrent /forget or /new invalidated this context version; skip stale writeback.
            return False

        conn.execute(
            """
            INSERT OR IGNORE INTO turns
                (turn_id, scope_id, context_version, actor_id, actor_name, messages_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                turn_id,
                self.scope.scope_id,
                expected_context_version,
                actor_id,
                actor_name,
                json.dumps(list(messages), ensure_ascii=False),
                time.time(),
            ),
        )
        return True
