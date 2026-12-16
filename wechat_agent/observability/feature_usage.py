"""Local, read-only counts from retained rows in currently enabled groups."""
import json
import time
from collections import Counter

from wechat_agent.core.tools import ToolRegistry
from wechat_agent.features import canonical
from wechat_agent.tools.all import register_all_tools

from .reader import TraceReader

# Never use names supplied by chat, a model, or a local extension as output keys.
_SKILLS = {"group_games", "group_insights", "social_share", "code_sandbox", "turtle_soup", "party_games"}
_ENABLED = "s.scope_type='group' AND s.enabled=1"
_LIVE = f"""FROM inbound_events e JOIN scopes s ON s.scope_id=e.scope_id
           WHERE {_ENABLED} AND e.ingest_mode='live' AND e.received_at BETWEEN ? AND ?"""


def _decode(raw, expected=dict):
    try:
        v = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
        return v if isinstance(v, expected) else None
    except (ValueError, RecursionError):
        return None


def _task(payload, registry, features):
    if payload.get("auto_url"):
        features["read_url"]["background"] += 1
    if payload.get("planner_trigger") in ("group_repeater", "ambient_bubble"):
        features["proactive"]["background"] += 1
    text = payload.get("text")
    if payload.get("is_command") is True and isinstance(text, str):
        match = registry.match_command(text)
        if match:
            features[canonical(match[0].name)]["commands"] += 1
        elif text.strip() and text.split(maxsplit=1)[0].lower() in ("/海龟汤", "/soup"):
            # Retain historic observations after unmounting the game.
            features["turtle_soup"]["commands"] += 1


def _turn(messages, known, features, skills):
    pending = {}
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "tool":
            key = msg.get("tool_call_id")
            name = pending.pop(key, None) if isinstance(key, str) else None
            if name and (_decode(msg.get("content")) or {}).get("ok") is True:
                features[canonical(name)]["tools_ok"] += 1
            continue
        calls = msg.get("tool_calls")
        if msg.get("role") != "assistant" or not isinstance(calls, list):
            continue
        for call in calls:
            if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
                continue
            fn = call["function"]
            name = fn.get("name")
            if not isinstance(name, str) or name not in known:
                continue
            features[canonical(name)]["tools"] += 1
            if isinstance(call.get("id"), str) and call["id"]:
                pending[call["id"]] = name
            if name == "read_skill":
                skill = (_decode(fn.get("arguments")) or {}).get("skill_name")
                if isinstance(skill, str) and skill in _SKILLS:
                    skills[skill] += 1


def report(config, *, days=7):
    if type(days) is not int or not 1 <= days <= 30:
        raise ValueError("days must be between 1 and 30")
    now = time.time()
    window = (now - days * 86400, now)
    registry = ToolRegistry()
    register_all_tools(registry, config=config)
    known = {s.name for s in registry.all_specs()} | {"turtle_soup"}
    names = {canonical(n) for n in known} | {"proactive", "group_digest"}
    features = {k: dict(commands=0, tools=0, tools_ok=0, background=0) for k in sorted(names)}
    skills = Counter()
    with TraceReader(config).snapshot() as db:
        groups = db.execute(f"SELECT COUNT(*) FROM scopes s WHERE {_ENABLED}").fetchone()[0]
        inbound, traced, first = db.execute(
            "SELECT COUNT(*), COUNT(NULLIF(e.trace_id,'')), MIN(e.received_at) " + _LIVE, window
        ).fetchone()
        coverage = dict(inbound=inbound, with_trace_id=traced, tasks=0, turns=0, invalid_rows=0,
                        span_hours=round((now - first) / 3600, 2) if first is not None else 0,
                        latest_digest_only=True)
        for row in db.execute(
            f"SELECT t.payload_json FROM inbox_tasks t JOIN (SELECT e.scope_id,e.event_id {_LIVE}) e "
            "ON t.event_id=e.event_id AND t.scope_id=e.scope_id", window
        ):
            coverage["tasks"] += 1
            payload = _decode(row[0])
            if payload is None:
                coverage["invalid_rows"] += 1
            else:
                _task(payload, registry, features)
        for row in db.execute(
            "SELECT t.messages_json FROM turns t JOIN scopes s ON t.scope_id=s.scope_id "
            f"WHERE {_ENABLED} AND t.created_at BETWEEN ? AND ?", window
        ):
            coverage["turns"] += 1
            messages = _decode(row[0], list)
            if messages is None:
                coverage["invalid_rows"] += 1
            else:
                _turn(messages, known, features, skills)
        features["reminder"]["background"] = db.execute(
            "SELECT COUNT(*) FROM outbound_commands c JOIN scopes s ON s.conversation_id=c.conversation_id "
            f"WHERE {_ENABLED} AND c.command_id LIKE 'remind-%' AND c.created_at BETWEEN ? AND ?", window
        ).fetchone()[0]
        features["group_digest"]["background"] = db.execute(
            "SELECT COUNT(*) FROM kv_state k JOIN scopes s ON k.key='digest:started:'||s.scope_id "
            f"WHERE {_ENABLED} AND k.updated_at BETWEEN ? AND ?", window
        ).fetchone()[0]
    return dict(days=days, groups=groups, coverage=coverage, features=features, skill_requests=dict(skills))
