"""Resolve a trace through the caller's authorized business scope before reading its timeline."""
from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from contextlib import closing

from .events import LABELS, STATES, code, token

_FACTS = """
SELECT e.trace_id, e.leader_trace_id, e.received_at, e.event_id, m.msg_type,
       t.status AS task, t.error AS task_error, t.updated_at AS task_time
FROM inbound_events e
LEFT JOIN inbox_tasks t ON t.event_id=e.event_id AND t.scope_id=e.scope_id
LEFT JOIN normalized_messages m ON m.event_id=e.event_id AND m.scope_id=e.scope_id
WHERE e.scope_id=? AND e.trace_id!=''
"""


def _command(c):
    return dict(command=token(c["command_id"]), kind=code(c["kind"], LABELS, "unknown"),
                status=code(c["status"], STATES, "uncertain"), attempts=c["attempts"],
                error=code(c["last_error"]) if c["last_error"] else "",
                created=c["created_at"], updated=c["updated_at"])


def _status(commands, confirmed, event, route):
    if commands:
        if len(commands) == confirmed:
            return "sent"
        if confirmed:
            return "partial"
        statuses = {c["status"] for c in commands}
        if "uncertain" in statuses:
            return "uncertain"
        if "failed" in statuses:
            return "failed"
        return "queued"
    if event["task"] == "failed" or event["task_error"] in {
            "auto_url_skipped", "auto_url_expired", "auto_url_dispatch_failed"}:
        return "failed"
    if route.get("status") == "failed":
        return "failed"
    if event["task"] in {"done", "dropped"} or route.get("status") == "skipped":
        return "skipped"
    if event["task"] in {"running", "pending", "claimed"} or route.get("status") == "running":
        return "running"
    return "unknown"


def _view(event, commands, spans):
    ingress = next((s for s in spans if s["stage"] == "ingress"), {})
    route = next((s for s in spans if s["stage"] == "route"), {})
    confirmed = sum(c["status"] == "sent" for c in commands)
    status = _status(commands, confirmed, event, route)
    start = ingress.get("started", event["received_at"])
    elapsed = None
    if status == "sent":
        elapsed = max(0, round((max(c["updated"] for c in commands) - start) * 1000))
    done = {(s["command"], s["status"]) for s in spans if s["stage"] in ("receipt", "expire")}
    queued = {s["command"] for s in spans if s["stage"] == "enqueue"}
    incomplete = not ingress or not route or any(
        c["command"] not in queued or (c["status"] in {"sent", "failed", "uncertain"}
                                        and (c["command"], c["status"]) not in done) for c in commands
    )
    detail = next((s for s in reversed(spans) if s["stage"] == "link" and s["reason"]), route)
    reason = detail.get("reason") or code(event["task_error"], fallback="")
    return dict(id=event["trace_id"], leader=event["leader_trace_id"], started=start,
                kind=ingress.get("name") or code(event["msg_type"], LABELS, "unknown"),
                version=ingress.get("version", ""), adapter=ingress.get("adapter", ""),
                reason=reason, status=status, commands=commands, confirmed=confirmed,
                duplicates=sum(s["stage"] == "duplicate" for s in spans),
                elapsed_ms=elapsed, incomplete=incomplete, spans=spans)


class TraceReader:
    def __init__(self, config, db):
        self.path = config.data_dir / "traces.sqlite3"
        self.db = db

    def _spans(self, keys):
        result = defaultdict(list)
        if not keys:
            return result
        uri = self.path.resolve().as_uri() + "?mode=ro"
        marks = ",".join("?" for _ in keys)
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=0.15)) as conn:
                conn.row_factory = sqlite3.Row
                for row in conn.execute(f"SELECT * FROM events WHERE trace IN ({marks}) ORDER BY started,rowid", keys):
                    span = dict(row)
                    result[span.pop("trace")].append(span)
        except (sqlite3.Error, OSError):
            pass
        return result

    def _read(self, scope_id, where, params):
        commands = defaultdict(list)
        with self.db.read() as c:
            rows = c.execute(_FACTS + where, (scope_id, *params)).fetchall()
            if not rows:
                return []
            keys = [row["trace_id"] for row in rows]
            marks = ",".join("?" for _ in keys)
            for row in c.execute(
                "SELECT trace_id,kind,status,attempts,command_id,last_error,created_at,updated_at "
                f"FROM outbound_commands WHERE trace_id!='' AND status!='cancelled' AND trace_id IN ({marks}) "
                "AND conversation_id=(SELECT conversation_id FROM scopes WHERE scope_id=?) ORDER BY created_at,rowid",
                (*keys, scope_id),
            ):
                commands[row["trace_id"]].append(_command(row))
        spans = self._spans(keys)
        return [_view(r, commands[r["trace_id"]], spans[r["trace_id"]]) for r in rows]

    def recent(self, scope_id, limit=50):
        rows = self._read(scope_id, " ORDER BY e.received_at DESC,e.rowid DESC LIMIT ?", (min(200, max(1, limit)),))
        for row in rows:
            del row["spans"]
        return rows

    def detail(self, scope_id, key):
        if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{32}", key):
            return None
        rows = self._read(scope_id, " AND e.trace_id=?", (key,))
        return rows[0] if rows else None
