"""Bounded read-only projections used by the online control panel."""
from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
import re
import sqlite3
import time

from wechat_agent.billing import BEIJING, YUAN
from wechat_agent.core.adapter_status import claims_paused, read_status
from wechat_agent.observability.events import code, LABELS, STATES
from wechat_agent.observability.reader import TraceReader
from wechat_agent.observability.writer import running_version

from .records import messages
from .server import PublicError

PHASES = ("active", "building", "deferred", "rejected", "rolled_back", "activating", "rollback_failed")
STAGES = ("ingress", "route", "model", "tool", "enqueue", "lease", "receipt")
REASONS = ("health", "rollback_failed", "voice_paths", "voice_preflight", "running_path", "tests", "verify",
           "privacy", "changed_lock", "missing_lock", "invalid_lock", "dependencies", "install", "archive")


def release(cfg):
    state = cfg.data_dir / "deploy_state"
    try:
        raw = json.loads((state / "release.json").read_text("utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    def revision(key, size=40):
        value = raw.get(key)
        if isinstance(value, str) and len(value) == size and re.fullmatch("[a-f0-9]+", value):
            return value[:12] if size == 40 else value
        return ""
    running = running_version(Path(__file__).resolve().parents[2], cfg.data_dir)
    return dict(phase=code(raw.get("phase"), PHASES, "unknown"), target=revision("target"),
                running=running or revision("running"), active=revision("active"), previous=revision("previous"),
                adapter=revision("adapter", 16), reason=code(raw.get("reason"), REASONS, "") if raw.get("reason") else "",
                updated=raw.get("updated_at") if type(raw.get("updated_at")) in (int, float) else None)


def latest(cfg):
    """Only anonymous stage facts. Missing telemetry never implies a failed login."""
    uri = (cfg.data_dir / "traces.sqlite3").resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as c:
            since = time.time() - 86400
            facts = {}
            for stage in STAGES:
                row = c.execute("SELECT started,status,reason,duration,name FROM events WHERE stage=? "
                                "AND started>? ORDER BY started DESC LIMIT 1", (stage, since)).fetchone()
                if row:
                    facts[stage] = dict(time=row[0], status=code(row[1], STATES), reason=code(row[2], fallback=""),
                                        duration=row[3], name=code(row[4], LABELS, ""))
            return facts
    except (sqlite3.Error, OSError):
        return {}


def peers(c):
    return [dict(id=r[0], group=r[1] == "group", name=r[2] or ("未命名群聊" if r[1] == "group" else "私聊"),
                 enabled=bool(r[3]), persona=r[4], count=r[5]) for r in c.execute(
        "SELECT scope_id,scope_type,display_name,enabled,persona,member_count FROM scopes "
        "WHERE scope_type IN ('group','dm') ORDER BY enabled DESC,scope_type DESC,display_name,scope_id")]


def known(c, key, *, group=False):
    if isinstance(key, str) and 0 < len(key) <= 256:
        row = c.execute("SELECT * FROM scopes WHERE scope_id=?", (key,)).fetchone()
        if row and row["scope_type"] in (("group",) if group else ("group", "dm")):
            return row
    raise PublicError("请先选择已同步的会话")


def summary(rt):
    now = time.time()
    today = datetime.fromtimestamp(now, BEIJING).date()
    day = today.isoformat()
    start = min(today.replace(day=1), today - timedelta(days=6)).isoformat()
    midnight = datetime.combine(today, datetime.min.time(), BEIJING).timestamp()
    cfg = rt.config
    with TraceReader(cfg, rt.db).snapshot() as c:
        adapter = read_status(c, now=now)
        paused = claims_paused(c, now)
        sessions = peers(c)
        queue = {k:0 for k in ("pending", "inflight", "uncertain", "failed", "retries")}
        queue["oldest"] = 0
        for status, n, first in c.execute("SELECT status,count(*),min(created_at) FROM outbound_commands "
                "WHERE status IN ('pending','inflight','uncertain') GROUP BY status"):
            queue[status] = n
            if status == "pending":
                queue["oldest"] = int(max(0, now - first))
        failed, retries, last = c.execute("SELECT sum(status='failed'),sum(max(0,attempts-1)),"
                "max(CASE WHEN status='sent' THEN updated_at END) FROM outbound_commands WHERE created_at>=?",
                (midnight,)).fetchone()
        queue.update(failed=failed or 0, retries=retries or 0, confirmed=last)
        queue["inbox"] = c.execute("SELECT count(*) FROM inbox_tasks WHERE status IN "
                                   "('pending','running','claimed')").fetchone()[0]
        row = c.execute("SELECT last_error FROM outbound_commands WHERE status IN ('failed','uncertain') "
                        "AND updated_at>=? ORDER BY updated_at DESC LIMIT 1", (midnight,)).fetchone()
        queue["reason"] = code(row[0]) if row else ""
        sent = {code(k, LABELS, "other"):v for k,v in c.execute(
            "SELECT kind,count(*) FROM outbound_commands WHERE status='sent' AND created_at>=? GROUP BY kind",
            (midnight,))}
        usage = c.execute("SELECT day,kind,sum(nano),count(*),sum(status='unpriced') FROM api_usage "
                          "WHERE day BETWEEN ? AND ? GROUP BY day,kind", (start, day)).fetchall()
    daily, counts, breakdown = {}, {}, {}
    unpriced = 0
    for d, kind, nano, calls, untagged in usage:
        daily[d] = daily.get(d, 0) + nano/YUAN
        counts[d] = counts.get(d, 0) + calls
        if d.startswith(day[:7]):
            label = code(kind, ("chat", "tts", "asr", "image", "vision", "model", "tool"))
            breakdown[label] = breakdown.get(label, 0) + nano/YUAN
            unpriced += untagged
    return dict(state="running", adapter=adapter, paused=paused, release=release(cfg), peers=sessions, sent=sent,
                queue=queue, day=day, daily=daily, counts=counts, breakdown=breakdown, month=sum(breakdown.values()),
                calls=sum(v for d,v in counts.items() if d.startswith(day[:7])), unpriced=unpriced,
                llm=cfg.codex_auth_path.is_file() if cfg.provider == "codex" else bool(cfg.openai_api_key),
                tts=bool(cfg.dashscope_api_key), admin=bool(cfg.admin_user_id), serviceTime=now,
                provider=cfg.provider, model=cfg.codex_model if cfg.provider == "codex" else cfg.openai_model,
                stages=latest(cfg), recorder=rt.telemetry.stats() if rt.telemetry else None)


def inspect(reader, action, args):
    key = args.get("scope")
    with reader.snapshot() as c:
        scope = known(c, key)
        if action == "messages":
            return messages(c, scope, args.get("before"))
        if action == "deliveries":
            rows = c.execute("SELECT kind,status,attempts,last_error,created_at,updated_at,trace_id "
                             "FROM outbound_commands WHERE conversation_id=? ORDER BY created_at DESC LIMIT 60",
                             (scope["conversation_id"],))
            return {"items": [dict(kind=code(r[0], LABELS), status=code(r[1], STATES | {"cancelled"}),
                                    attempts=r[2], reason=code(r[3]) if r[3] else "", started=r[4], updated=r[5],
                                    trace=r[6] if re.fullmatch("[a-f0-9]{32}", r[6]) else "") for r in rows]}
    if action == "traces":
        return {"items": reader.recent(key, 80)}
    if action == "compare":
        hours = args.get("hours", 24)
        if type(hours) is not int or hours not in (1, 6, 24, 72, 168):
            raise PublicError("请选择有效的对比时段")
        return reader.compare(key, hours=hours, limit=2000)
    detail = reader.detail(key, args.get("trace"))
    if not detail:
        raise PublicError("该会话中未找到这条轨迹")
    return detail
