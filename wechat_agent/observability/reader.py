"""Resolve a trace through the caller's authorized business scope before reading its timeline."""
from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from contextlib import closing, contextmanager

from wechat_agent.core import share_review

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


def _commands(conn, scope_id, keys, *, video=False):
    marks = ",".join("?" for _ in keys)
    # Only project a boolean from bundle metadata. Never fetch its text or list of files.
    flag = """
        , CASE WHEN kind='video' THEN 1
               WHEN kind='forward_bundle' AND json_valid(text) THEN EXISTS(
                   SELECT 1 FROM json_each(outbound_commands.text,'$.items') i
                   WHERE CASE WHEN i.type='object' THEN json_extract(i.value,'$.kind')='video' END
               ) ELSE 0 END AS has_video
    """ if video else ""
    grouped = defaultdict(list)
    for row in conn.execute(
        "SELECT trace_id,kind,status,attempts,command_id,last_error,created_at,updated_at "
        f"{flag} FROM outbound_commands WHERE trace_id!='' AND status!='cancelled' AND trace_id IN ({marks}) "
        "AND conversation_id=(SELECT conversation_id FROM scopes WHERE scope_id=?) ORDER BY created_at,rowid",
        (*keys, scope_id),
    ):
        entry = _command(row)
        if video:
            entry["video"] = bool(row["has_video"])
        grouped[row["trace_id"]].append(entry)
    return grouped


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


def _flow(spans, reason):
    """Summarize observed stages without inferring a model turn from a provider request."""
    stages = {s["stage"] for s in spans}
    if "planner" in stages:
        return "planner_agent" if "model" in stages else "planner_only"
    if "model" in stages:
        return "direct_agent"
    if "link" in stages or reason.startswith("auto_url_"):
        return "automatic_link"
    if "command_commit" in stages or reason == "command_handled":
        return "direct_command"
    if stages & share_review.STAGES:
        return "review_only"
    if "transcribe" in stages:
        return "transcribe"
    return ""


def _review(spans):
    # One turn can read several links. Surface a refusal before any successful read.
    reviews = [s for s in spans if s["stage"] in share_review.STAGES]
    if not reviews:
        return None
    event = max(reversed(reviews), key=lambda s: {"rejected": 2, "uncertain": 1}.get(s["status"], 0))
    reason = code(event["reason"])
    return dict(stage=event["stage"], category=share_review.CATEGORIES.get(reason, "unknown"),
                source=code(event["name"], share_review.SOURCES, "unknown"), reason=reason,
                status=code(event["status"], STATES, "uncertain"))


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
                flow=_flow(spans, reason), review=_review(spans),
                duplicates=sum(s["stage"] == "duplicate" for s in spans),
                elapsed_ms=elapsed, incomplete=incomplete, spans=spans)


class TraceReader:
    def __init__(self, config, db=None):
        self.path = config.data_dir / "traces.sqlite3"
        self.db = db
        self.db_path = db.db_path if db is not None else config.db_path

    @contextmanager
    def snapshot(self):
        """Separate read-only WAL snapshot. Never acquire the runtime's transaction lock."""
        uri = self.db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            yield conn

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
        with (self.db.read() if self.db is not None else self.snapshot()) as c:
            rows = c.execute(_FACTS + where, (scope_id, *params)).fetchall()
            if not rows:
                return []
            keys = [row["trace_id"] for row in rows]
            commands = _commands(c, scope_id, keys)
        spans = self._spans(keys)
        return [_view(r, commands[r["trace_id"]], spans[r["trace_id"]]) for r in rows]

    def compare(self, scope_id, *, hours=24, limit=5000, kind="", route="", version="", model="", policy="", adapter=""):
        from .comparison import compare

        return compare(self, scope_id, hours=hours, limit=limit, kind=kind, route=route, version=version,
                       model=model, policy=policy, adapter=adapter)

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
