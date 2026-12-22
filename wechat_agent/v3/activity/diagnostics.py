"""Closed vocabulary for model observations and user-facing run summaries. Never copy exception text."""

from __future__ import annotations

import json

from ..contracts import digest, encode
from ..reporting.sharing import delivery_owner
from . import goal_projection, lookup
from .diagnostic_codes import (
    _ALIASES,
    CHANNELS,
    CODES,
    DELIVERY_CAUSES,
    FEATURES,
    PROVIDERS,
    TOOLS,
    TRANSIENT,
    WHY,
    attempt,
    code,
    requirement,
    transport,
)

__all__ = [
    "CHANNELS",
    "CODES",
    "FEATURES",
    "PROVIDERS",
    "TOOLS",
    "TRANSIENT",
    "WHY",
    "attempt",
    "code",
    "compact",
    "previous",
    "reasons",
    "record",
    "requirement",
    "summary",
    "transport",
]

TTL_MS = lookup.PROMPT_MS
MAX_CONTEXT_BYTES = 300


def _safe_attempts(rows):
    return [attempt(r.get("provider"), r.get("detail")) for r in rows[:12] if isinstance(r, dict)]


def record(db, run, step, name, result):
    if result.get("requirement") in FEATURES:
        from ..persistence.storage import trace
        trace(db, run["s"], run["id"], "requirement", result["requirement"], run["anchor"])
    attempts = _safe_attempts(result.get("attempts", []))
    for gap in result.get("gaps", ()):
        reason = code(gap.get("safe_code"))
        if reason in WHY and not any(a["detail"] == reason for a in attempts):
            attempts.append(attempt("local", reason))
    db.execute(
        "INSERT OR REPLACE INTO diagnostic_steps VALUES(?,?,?,?,?,?,?)",
        (
            run["s"],
            run["id"],
            run["revision"],
            step,
            name if name in TOOLS else "mcp" if name.startswith("mcp_") else "runner",
            code(result.get("safe_code")),
            encode(attempts[:12]),
        ),
    )


def _delivery(db, row):
    owner = delivery_owner(db, row["s"], row["id"]) if row["state"] == "committed" else row["id"]
    if not owner:
        return {"state": "failed", "failed_reason": "cancelled"}
    states = [
        item[0]
        for item in db.execute(
            "SELECT state FROM outbox WHERE s=? AND run=? AND part>=0 ORDER BY part", (row["s"], owner)
        )
    ]
    if not states:
        return {"state": "none"}
    if all(state == "confirmed" for state in states):
        return {"state": "confirmed"}
    reason = next(
        (
            err
            for value, err in (
                ("uncertain", "delivery_uncertain"),
                ("failed", "delivery_failed"),
                ("expired", "delivery_expired"),
                ("cancelled", "cancelled"),
            )
            if value in states
        ),
        "",
    )
    if reason:
        state = "partial" if "confirmed" in states else "uncertain" if "uncertain" in states else "failed"
        return {"state": state, "failed_reason": reason}
    return {"state": "pending"}


def _steps(db, row):
    key = (row["s"], row["id"], row["revision"])
    steps = []
    for step in db.execute(
        "SELECT * FROM diagnostic_steps WHERE s=? AND run=? AND revision=? ORDER BY step LIMIT 12", key
    ):
        attempts = _safe_attempts(json.loads(step["attempts"]))
        item = {
            "tool": step["tool"] if step["tool"] in TOOLS else "runner",
            "safe_code": code(step["safe_code"]),
        }
        if attempts:
            item["provider_attempts"] = attempts
        steps.append(item)
    # Only fixed trace codes can cross this boundary. Never include arbitrary stage/exception strings.
    for stage, reason in db.execute(
        "SELECT stage,code FROM trace WHERE s=? AND run=? AND seq>coalesce((SELECT max(seq) FROM trace "
        "WHERE s=? AND run=? AND code='amended'),0) ORDER BY seq",
        (*key[:2], *key[:2]),
    ):
        value = _ALIASES.get(reason, reason)
        if value not in WHY or value == "unknown" or (value in DELIVERY_CAUSES and stage != "delivery"):
            continue
        if value == "model_unavailable" and steps and steps[-1]["tool"] == "model":
            continue
        tool = {"delivery": "delivery", "share": "web_fetch", "review": "web_fetch"}.get(
            stage, "model" if reason.startswith("model_") else "runner"
        )
        steps.append({"tool": tool, "safe_code": value})
    for step in steps:
        step["status"] = "completed" if step["safe_code"] == "ok" else "failed"
    return steps[-12:]


def reasons(data):
    values = [
        step["safe_code"]
        for step in data.get("steps", ())
        if step["tool"] == "delivery" and step["safe_code"] in DELIVERY_CAUSES
    ]
    values.append(data["delivery"].get("failed_reason"))
    for step in data.get("steps", []):
        attempts = step.get("provider_attempts", [])
        if step["safe_code"] == "result_unknown" and any(a["provider"] == "hosted" for a in attempts):
            values.append("hosted_unknown")
            continue
        external_denial = any(
            a["provider"] in ("tavily", "x_api", "hosted") and a["detail"] == "permission_denied"
            for a in attempts
        )
        values.extend(
            "upstream_forbidden"
            if a["detail"] == "permission_denied" and a["provider"] in ("tavily", "x_api", "hosted")
            else a["detail"]
            for a in attempts
        )
        if not (external_denial and step["safe_code"] == "permission_denied"):
            values.append(step["safe_code"])
    return list(dict.fromkeys(v for v in values if v in WHY))


def summary(db, row, *, public=False, item=""):
    if public:
        # Never aggregate a quoted item with other packets of the same multi-part reply.
        sent = db.execute(
            "SELECT 1 FROM outbox WHERE s=? AND run=? AND id=? AND state='confirmed'",
            (row["s"], row["id"], item),
        ).fetchone()
        return {"delivery": {"state": "confirmed" if sent else "none"}}
    delivery = _delivery(db, row)
    data = {
        "run_ref": digest(row["s"], row["id"], row["revision"])[:12],
        "steps": _steps(db, row),
        "delivery": delivery,
    }
    goals = goal_projection.read(db, row)
    if goals:
        data["goals"] = goals
    bad = reasons(data)
    if row["state"] == "cancelled":
        state = "cancelled"
    elif row["state"] in ("queued", "running"):
        state = "pending"
    elif goals and any(g["result"] != "completed" for g in goals):
        state = "partial" if any(g["result"] in ("completed", "partial") for g in goals) else "failed"
    elif bad or row["state"] != "committed":
        state = (
            "partial"
            if (
                goals
                or row["state"] == "committed"
                and row["reason"] == "create"
                or any(i["safe_code"] == "ok" for i in data["steps"])
                or delivery["state"] == "partial"
                or (
                    row["state"] == "committed"
                    and row["reason"] == "answer"
                    and "incomplete_material" in bad
                    and delivery["state"] in ("confirmed", "pending")
                )
            )
            else "failed"
        )
    else:
        state = "completed"
    data["status"] = state
    data["degraded"] = state == "partial"
    if any(c in bad for c in ("permission_denied", "feature_disabled", "service_unavailable")):
        missing = db.execute(
            "SELECT code FROM trace WHERE s=? AND run=? AND stage='requirement' AND seq>coalesce("
            "(SELECT max(seq) FROM trace WHERE s=? AND run=? AND code='amended'),0) ORDER BY seq DESC LIMIT 1",
            (row["s"], row["id"], row["s"], row["id"]),
        ).fetchone()
        if missing and missing[0] in FEATURES:
            data["missing_requirements"] = [FEATURES[missing[0]]]
    return data


def _recent(db, s, actor, through, now, *, quote="", exceptional=True, automatic=False, before=None, explain=False):
    row = lookup.target(db, s, actor, through, now, quote=quote, automatic=automatic, before=before)
    if not row:
        return None
    public = row["actor"] != actor
    # A plain response to an unresolved task is not evidence of a new operation.
    # Follow exactly one pinned edge, never search backwards for a convenient error.
    if not (quote or public) and row["state"] == "committed" and row["reason"] == "answer":
        root = db.execute(
            "SELECT r.*,d.expires AS cutoff FROM diagnostic_refs d JOIN runs r "
            "ON r.s=d.s AND r.id=d.source AND r.revision=d.revision AND r.actor=? "
            "WHERE d.s=? AND d.run=? AND NOT d.public AND NOT EXISTS("
            "SELECT 1 FROM diagnostic_steps t WHERE t.s=d.s AND t.run=d.run AND t.revision=?) "
            "AND NOT EXISTS(SELECT 1 FROM outbox o WHERE o.s=d.s AND o.run=d.run "
            "AND (o.kind!='text' OR o.state!='confirmed'))",
            (actor, s, row["id"], row["revision"]),
        ).fetchone()
        if root:
            if now >= root["cutoff"] or not lookup.visible(db, root, now):
                return None
            row = root
    last = (
        db.execute(
            "SELECT max(at) FROM trace WHERE s=? AND run=? AND (stage='run' "
            "OR stage='delivery' AND code IN ('failed','uncertain','expired','cancelled'))",
            (s, row["id"]),
        ).fetchone()[0]
        or row["anchor"]
    )
    if not 0 <= now - last < lookup.ISSUE_MS:
        return None
    info = summary(db, row, public=public, item=quote)
    issue = not public and info["status"] in ("partial", "failed")
    if now - last >= TTL_MS:
        if not (explain and issue):
            return None
        info["historical"] = True
    if exceptional and (public or info["status"] == "completed"):
        return None
    return row, info, last + (lookup.ISSUE_MS if issue else TTL_MS), public


def previous(db, run, now, *, quote='', explain=False):
    """Use one source for both execution and delivery, even if older receipts arrive late."""
    recent = _recent(
        db,
        run["s"],
        run["actor"],
        run["through_seq"],
        now,
        exceptional=False,
        automatic=True,
        before=run["id"], quote=quote, explain=explain,
    )
    bound = db.execute("SELECT source,revision,expires FROM diagnostic_refs WHERE s=? AND run=?",
                       (run["s"],run["id"])).fetchone()
    if bound and (not recent or now >= bound[2] or (recent[0]["id"],recent[0]["revision"]) != tuple(bound[:2])):
        return None
    return recent


def compact(info):
    """Bound the injected projection, keeping full structured attempts for direct follow-ups."""
    result = {k: v for k, v in info.items() if k not in ("steps", "goals")}
    result["steps"] = []
    for step in reversed(info["steps"]):
        attempts = step.get("provider_attempts", [])
        bad = next((a for a in attempts if a["detail"] != "ok"), None)
        if not bad and step["safe_code"] == "ok":
            continue
        summary = {"tool": step["tool"], "safe_code": bad["detail"] if bad else step["safe_code"]}
        if bad:
            summary["provider"] = bad["provider"]
            if attempts[-1]["detail"] == "ok":
                summary["fallback"] = attempts[-1]["provider"]
        for remove in ("fallback", "provider", None):
            candidate = dict(result, steps=[summary, *result["steps"]])
            if len(encode(candidate).encode()) <= MAX_CONTEXT_BYTES:
                result = candidate
                break
            summary.pop(remove, None)
    return result
