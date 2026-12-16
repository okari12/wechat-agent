"""Scoped release comparison. Counts are per leader, command, or logical request as named."""
from __future__ import annotations

import math
import re
import time
from collections import Counter, defaultdict

from .events import code, token
from .reader import _FACTS, _commands, _view

MIN_SAMPLE = 20
_ROUTES = {"command", "automatic_link", "proactive", "conversation", "ambient", "other"}
_KINDS = {"text", "card", "quote", "image", "voice", "file", "video", "sticker", "forward", "system", "unknown"}
_TIMINGS = {"queue", "planner", "model", "tool", "transcode", "lease", "receipt", "fetch", "download"}
_TAGS = {"version": r"[0-9a-f]{12}|local", "adapter": r"[0-9a-f]{16}",
         "policy": r"[0-9a-f]{7}", "model": r"[0-9a-f]{16}"}


def _tag(name, raw):
    return raw if isinstance(raw, str) and re.fullmatch(_TAGS[name], raw) else "unknown"


def _route(row):
    reason = row["reason"]
    if reason.startswith("auto_url_") or any(s["stage"] == "link" for s in row["spans"]):
        return "automatic_link"
    if reason == "command_handled" or any(s["stage"] == "command_commit" for s in row["spans"]):
        return "command"
    if reason in {"group_repeater", "ambient_bubble", "sticker_only", "sticker_only_no_match",
                  "proactive_cooldown", "proactive_disabled", "sticker_disabled"}:
        return "proactive"
    if reason in {"group_ambient_recorded", "planner_skip", "group_other_member_mention_skipped"}:
        return "ambient"
    if reason == "agent_replied" or any(s["stage"] == "model" for s in row["spans"]):
        return "conversation"
    return "other"


def _latency(samples):
    count = len(samples)
    data = sorted(samples) if count >= MIN_SAMPLE else []
    def percentile(q):
        return round(data[math.ceil(count * q) - 1]) if data else None
    return dict(count=count, p50_ms=percentile(0.5), p95_ms=percentile(0.95))


def _rate(n, total):
    return round(n / total, 5) if total >= MIN_SAMPLE else None


def _retry_stats(spans, retry):
    # Each caller can issue several logical requests under the same parent.
    # Only a new attempt counts as a retry, not a backoff that exhausted the deadline.
    attempts = {}
    for span in spans:
        parent = span["parent"]
        if span["stage"] == "retry":
            retry["extra_ms"] += span["duration"]
        if span["stage"] != "request":
            continue
        if span["count"] == 1:
            attempts[parent] = span["status"]
        elif span["count"] > 1 and attempts.get(parent) == "failed":
            retry["requests"] += int(span["count"] == 2)
            retry["extra_attempts"] += 1
            retry["extra_ms"] += span["duration"]
            retry["recovered"] += int(span["status"] == "ok")
            attempts[parent] = span["status"]


def _video_stats(row, video):
    media = [s for s in row["spans"] if s["name"] == "transfer" and s["stage"] in {"media", "download"}
             and s["reason"] != "not_video"]
    clips = [cmd for cmd in row["commands"] if cmd["video"]]
    if not (media or clips):
        return
    video["eligible"] += 1
    if any(cmd["status"] == "sent" for cmd in clips):
        video["confirmed"] += 1
        return
    if clips:
        reason = "delivery_unconfirmed" if any(c["status"] == "uncertain" for c in clips) else (
            "failed" if all(c["status"] == "failed" for c in clips) else "pending"
        )
    else:
        reason = next((code(s["reason"]) for s in reversed(media) if s["status"] != "ok"), "missing")
    video["reasons"][reason] += 1


def _fees(charges, fees):
    for row in charges:
        fees["rows"] += 1
        status = row["status"]
        if status in ("reported", "estimated"):
            fees[status + "_nano"] += row["nano"]
        else:
            fees[status if status in ("rejected", "unpriced") else "unknown"] += 1


class _Release:
    def __init__(self):
        self.counts = dict.fromkeys((
            "inbound", "responses", "confirmed", "partial", "pending", "uncertain", "failed",
            "timeouts", "commands", "followers", "skipped", "duplicates", "incomplete", "unclassified",
            "reclaims", "retried_commands", "recovered_commands", "proactive", "proactive_confirmed",
        ), 0)
        self.dimensions = {name: Counter() for name in ("routes", "kinds", "adapters", "policies", "models")}
        self.stages = defaultdict(list)
        self.video = dict(eligible=0, confirmed=0, reasons=Counter())
        self.retries = dict(requests=0, extra_attempts=0, extra_ms=0, recovered=0)
        self.outcomes = Counter()
        self.fees = dict(reported_nano=0, estimated_nano=0, unpriced=0, unknown=0, rejected=0, rows=0)
        self.has_reported = False
        self.elapsed = []
        self.pending_since = None
        self.first = self.latest = None

    def add(self, row, dimensions, charges):
        counts = self.counts
        start = row["started"]
        self.first = start if self.first is None else min(start, self.first)
        self.latest = start if self.latest is None else max(start, self.latest)
        counts["inbound"] += 1
        counts["incomplete"] += int(row["incomplete"])
        counts["duplicates"] += row["duplicates"]
        for field, label in (("routes", "route"), ("kinds", "kind"), ("adapters", "adapter"),
                             ("models", "model"), ("policies", "policy")):
            self.dimensions[field][dimensions[label]] += 1
        if row["leader"]:
            counts["followers"] += 1
            return

        self.outcomes[code(row["reason"], fallback="other")] += 1
        spans, commands = row["spans"], row["commands"]
        self.has_reported |= any(f['status'] == 'reported' for f in charges)
        _fees(charges, self.fees)
        _retry_stats(spans, self.retries)
        _video_stats(row, self.video)
        for s in spans:
            if s["stage"] not in _TIMINGS:
                continue
            if s["stage"] == "lease" and s["count"] != 1:
                continue
            if s["stage"] == "receipt" and (s["status"] != "sent" or s["reason"] == "late_ack"):
                continue
            self.stages[s["stage"]].append(s["duration"])

        status = row["status"]
        if status in {"skipped", "unknown"}:
            counts["skipped" if status == "skipped" else "unclassified"] += 1
            return
        if dimensions["route"] == "proactive":
            counts["proactive"] += 1
            counts["proactive_confirmed"] += int(status == "sent")
            return
        counts["responses"] += 1
        counts["commands"] += len(commands)
        for c in commands:
            if c["attempts"] > 1:
                counts["reclaims"] += c["attempts"] - 1
                counts["retried_commands"] += 1
                counts["recovered_commands"] += int(c["status"] == "sent")
        states = {c["status"] for c in commands}
        counts["partial"] += int(status == "partial")
        if status in ("running", "queued") or states & {"pending", "inflight"}:
            counts["pending"] += 1
            self.pending_since = start if self.pending_since is None else min(start, self.pending_since)
        counts["uncertain"] += int("uncertain" in states)
        counts["failed"] += int(status == "failed" or "failed" in states)
        if status == "sent":
            counts["confirmed"] += 1
            self.elapsed.append(row["elapsed_ms"])
        elif any(s["reason"] in {"timeout", "link_timeout", "turn_timeout_exceeded"} for s in spans):
            counts["timeouts"] += 1

    def finish(self, version, now):
        n = self.counts["confirmed"]
        self.retries["extra_ms"] = round(self.retries["extra_ms"])
        self.retries["recovery_rate"] = _rate(self.retries["recovered"], self.retries["requests"])
        self.fees["reported_per_confirmed_nano"] = (
            round(self.fees["reported_nano"] / n) if n >= MIN_SAMPLE and self.has_reported else None
        )
        self.video["rate"] = _rate(self.video["confirmed"], self.video["eligible"])
        return dict(version=version, first=self.first, latest=self.latest, **self.counts, **self.dimensions,
                    confirmation_rate=_rate(n, self.counts["responses"]),
                    oldest_pending_s=None if self.pending_since is None else max(0, int(now - self.pending_since)),
                    latency=_latency(self.elapsed), stages={k: _latency(v) for k, v in self.stages.items()},
                    retries=self.retries, video=self.video, fees=self.fees, outcomes=self.outcomes)


def _read_charges(conn, scope_id, events):
    grouped = defaultdict(list)
    marks = ",".join("?" for _ in events)
    rows = conn.execute(
        f"SELECT event_id,model,status,nano FROM api_usage WHERE scope_id=? AND event_id IN ({marks})",
        (scope_id, *(e["event_id"] for e in events)),
    )
    for item in rows:
        grouped[item["event_id"]].append(item)
    return grouped


def _summarize(reader, conn, scope_id, start, end, limit, filters):
    total, tracked = conn.execute(
        "SELECT count(*),coalesce(sum(trace_id!=''),0) FROM inbound_events "
        "WHERE scope_id=? AND received_at>=? AND received_at<?", (scope_id, start, end),
    ).fetchone()
    rows = conn.execute(
        _FACTS + " AND e.received_at>=? AND e.received_at<? ORDER BY e.received_at DESC,e.rowid DESC LIMIT ?",
        (scope_id, start, end, limit),
    )
    releases = defaultdict(_Release)
    scanned = observed = complete = 0
    while batch := rows.fetchmany(160):
        traces = [e["trace_id"] for e in batch]
        spans = reader._spans(traces)
        commands = _commands(conn, scope_id, traces, video=True)
        charges = _read_charges(conn, scope_id, batch)
        for event in batch:
            key = event["trace_id"]
            row = _view(event, commands[key], spans[key])
            ingress = next((s for s in spans[key] if s["stage"] == "ingress"), {})
            scanned += 1
            observed += int(bool(ingress))
            complete += int(not row["incomplete"])
            fees = charges[event["event_id"]]
            models = sorted({f["model"] for f in fees if f["model"]})
            policy = ingress.get("count", 0)
            dimensions = dict(
                kind=row["kind"] if row["kind"] in _KINDS else "unknown", route=_route(row),
                version=_tag("version", row["version"]), adapter=_tag("adapter", row["adapter"]),
                policy=_tag("policy", f"{policy:07x}") if isinstance(policy, int) and policy else "unknown",
                model=token("\n".join(models)) if models else "unknown",
            )
            if all(not value or dimensions[k] == value for k, value in filters.items()):
                releases[dimensions["version"]].add(row, dimensions, fees)

    versions = [bucket.finish(version, end) for version, bucket in releases.items()]
    return dict(start=start, end=end, total=total, tracked=tracked, scanned=scanned,
                truncated=tracked > scanned, observed=observed, complete=complete,
                min_sample=MIN_SAMPLE, versions=sorted(versions, key=lambda v: v["latest"], reverse=True))


def compare(reader, scope_id, *, hours, limit, **filters):
    """Read one previously authorized scope. Never retain IDs, messages, URLs or raw provider names."""
    if type(hours) is not int or not 1 <= hours <= 30 * 24 or type(limit) is not int or not 1 <= limit <= 5000:
        raise ValueError("invalid comparison window")
    if ((filters["kind"] and filters["kind"] not in _KINDS)
            or (filters["route"] and filters["route"] not in _ROUTES)):
        raise ValueError("invalid comparison category")
    for key in _TAGS:
        if filters[key] and filters[key] != _tag(key, filters[key]):
            raise ValueError("invalid comparison tag")
    end = time.time()
    with reader.snapshot() as conn:
        return _summarize(reader, conn, scope_id, end - hours * 3600, end, limit, filters)
