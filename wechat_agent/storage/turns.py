"""Scoped inbox ownership and settlement in the caller's transaction."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass


def payload(raw):
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def finish(conn, scope_id, task_id, reason="", *, status="done"):
    return conn.execute(
        "UPDATE inbox_tasks SET status=?,error=?,updated_at=? WHERE task_id=? AND scope_id=? AND status='pending'",
        (status, reason, time.time(), task_id, scope_id),
    ).rowcount


def allow_publish(conn, scope, peers, task_id, followers=()):
    """Group or adapter permissions may have changed while a model or tool was running."""
    if (peers is None or scope.conversation_id in peers) and (
        scope.scope_type != "group" or conn.execute(
            "SELECT 1 FROM scopes WHERE scope_id=? AND conversation_id=? AND enabled=1",
            (scope.scope_id, scope.conversation_id),
        ).fetchone()
    ):
        return True
    batch = TurnBatch(scope.scope_id, task_id, tuple(followers))
    batch.settle(conn, "group_disabled_while_queued", status="dropped", release=False)
    return False


@dataclass(frozen=True)
class TurnBatch:
    scope: str
    leader: str
    followers: tuple[str, ...] = ()

    def claim(self, conn, sender, account_id, semantic_skip, planner_trigger):
        """Only claim compatible pending rows owned by this turn's speaker."""
        rows = conn.execute(
            "SELECT t.task_id,t.payload_json FROM inbox_tasks t LEFT JOIN inbound_events e "
            "ON e.event_id=t.event_id AND e.scope_id=t.scope_id "
            "WHERE t.scope_id=? AND t.status='pending' AND t.task_id!=? AND COALESCE(e.account_id,'')=? "
            "ORDER BY t.created_at,t.rowid LIMIT 6", (self.scope, self.leader, account_id or ""),
        ).fetchall()
        extra = {}
        for row in rows:
            data = payload(row["payload_json"])
            if (not sender or data.get("sender_id") != sender or not isinstance(data.get("text"), str)
                    or not data["text"].strip()
                    or any(data.get(k) for k in ("is_command", "is_special", "empty_mention", "has_media",
                                                  "has_refer", "auto_url"))
                    or bool(data.get("allow_semantic_skip")) != bool(semantic_skip)
                    or (data.get("planner_trigger") or "") != (planner_trigger or "")):
                continue
            extra[row["task_id"]] = data["text"].strip()
        if not extra:
            return self, ()
        now = time.time()
        conn.executemany(
            "UPDATE inbox_tasks SET status='claimed',error='batched_single_flight',updated_at=?,job_owner=? "
            "WHERE scope_id=? AND task_id=? AND status='pending'",
            ((now, self.leader, self.scope, key) for key in extra),
        )
        return TurnBatch(self.scope, self.leader, tuple(extra)), tuple(extra.values())

    def settle(self, conn, reason="", *, status="done", release=False):
        """A failed transaction cannot reopen a committed leader or another batch's followers."""
        if not finish(conn, self.scope, self.leader, reason, status=status):
            if status == "failed":
                return False
            raise RuntimeError("turn_no_longer_pending")
        if self.followers:
            now = time.time()
            if release:
                conn.executemany(
                    "UPDATE inbound_events SET leader_trace_id='' WHERE scope_id=? AND event_id=("
                    "SELECT event_id FROM inbox_tasks WHERE scope_id=? AND task_id=? AND status='claimed' AND job_owner=?)",
                    ((self.scope, self.scope, key, self.leader) for key in self.followers),
                )
            target = "pending" if release else status
            note = "" if release else "batched_single_flight" if status == "done" else reason
            conn.executemany(
                "UPDATE inbox_tasks SET status=?,error=?,updated_at=?,job_owner='' "
                "WHERE scope_id=? AND task_id=? AND status='claimed' AND job_owner=?",
                ((target, note, now, self.scope, key, self.leader) for key in self.followers),
            )
        return True


def release_on_startup(conn, allowed, now):
    """Only startup of the serving process may reclaim an interrupted synchronous batch."""
    where = ("status='claimed' AND error='batched_single_flight' AND "
             "(? IS NULL OR scope_id IN (SELECT scope_id FROM scopes WHERE conversation_id IN "
             "(SELECT value FROM json_each(?))))")
    conn.execute("UPDATE inbound_events SET leader_trace_id='' WHERE event_id IN "
                 "(SELECT event_id FROM inbox_tasks WHERE " + where + ")", (allowed, allowed))
    conn.execute("UPDATE inbox_tasks SET status='pending',job_owner='',error='',updated_at=? WHERE " + where,
                 (now, allowed, allowed))
