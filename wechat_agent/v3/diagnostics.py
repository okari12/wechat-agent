"""Closed vocabulary for model observations and user-facing run summaries. Never copy exception text."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from . import goal_projection
from .activity import lookup, projection
from .contracts import digest, encode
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
from .report_sharing import delivery_owner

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
    "explain",
    "previous",
    "reasons",
    "record",
    "requirement",
    "summary",
    "target",
    "transport",
]

TTL_MS = lookup.PROMPT_MS
MAX_CONTEXT_BYTES = 300
_CHANNEL_QUERY = re.compile(
    r"(?:刚才|刚刚|上次|这次)(?:是|你)?(?:怎么查的|怎么搜的|用的什么搜索|用什么渠道查的|走的哪个渠道)[？?。]?"
)


def _safe_attempts(rows):
    return [attempt(r.get("provider"), r.get("detail")) for r in rows[:12] if isinstance(r, dict)]


def record(db, run, step, name, result):
    if result.get("requirement") in FEATURES:
        from .storage import trace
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
            "SELECT state FROM outbox WHERE s=? AND run=? ORDER BY part", (row["s"], owner)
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


def _recent(db, s, actor, through, now, *, quote="", exceptional=True, automatic=False, before=None):
    row = lookup.target(db, s, actor, through, now, quote=quote, automatic=automatic, before=before)
    if not row:
        return None
    public = row["actor"] != actor
    last = (
        db.execute(
            "SELECT max(at) FROM trace WHERE s=? AND run=? AND (stage='run' "
            "OR stage='delivery' AND code IN ('failed','uncertain','expired','cancelled'))",
            (s, row["id"]),
        ).fetchone()[0]
        or row["anchor"]
    )
    if not 0 <= now - last < TTL_MS:
        return None
    info = summary(db, row, public=public, item=quote)
    if exceptional and (public or info["status"] == "completed"):
        return None
    return row, info, last + TTL_MS, public


def previous(db, run, now):
    """Use one source for both execution and delivery, even if older receipts arrive late."""
    return _recent(
        db,
        run["s"],
        run["actor"],
        run["through_seq"],
        now,
        exceptional=False,
        automatic=True,
        before=run["id"],
    )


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


@dataclass(frozen=True)
class Reference:
    """An empty reference answers a direct status request without granting a fresh action."""

    source: str = ""
    revision: int = 0
    expires: int = 0
    public: bool = False

    def bind(self, db, scope, run):
        if self.source:
            db.execute(
                "INSERT INTO diagnostic_refs VALUES(?,?,?,?,?,?)",
                (scope, run, self.source, self.revision, self.expires, int(self.public)),
            )


def target(db, s, msg, through, now, *, direct=False):
    value = msg.text.strip()
    bare = bool(re.fullmatch(r"[?？]{1,3}", value))
    if not bare and not (direct or msg.addressed or msg.reply_to):
        return None
    status = projection.status_question(value)
    if (
        not bare
        and not status
        and not _CHANNEL_QUERY.fullmatch(value)
        and not re.fullmatch(
            r"(?:刚才|刚刚|上次|之前|这次|那条)?(?:为啥|为什么|怎么|咋|什么原因).{0,10}"
            r"(?:没(?:有)?(?:成功|发|收到|回复|图|搜到|完成|结果|声音|回)|失败|跳过|报错|不行|发不出|做不到|回事).{0,10}",
            value,
        )
    ):
        return None
    recent = _recent(
        db,
        s,
        msg.actor,
        through,
        now,
        quote=msg.reply_to,
        exceptional=bare and not msg.reply_to,
        automatic=not _CHANNEL_QUERY.fullmatch(value),
    )
    if recent:
        row, _, expires, public = recent
        return Reference(row["id"], row["revision"], expires, public)
    if status and (direct or msg.addressed):
        return Reference()
    return None


def explain(db, run, now):
    ref = db.execute("SELECT * FROM diagnostic_refs WHERE s=? AND run=?", (run["s"], run["id"])).fetchone()
    row = (
        db.execute(
            "SELECT * FROM runs WHERE s=? AND id=? AND revision=?", (run["s"], ref["source"], ref["revision"])
        ).fetchone()
        if ref
        else None
    )
    if (
        not row
        or ref["expires"] <= now
        or not lookup.visible(db, row, now)
        or (not ref["public"] and row["actor"] != run["actor"])
        or (ref["public"] and not lookup.public_visible(db, row, run["actor"]))
    ):
        return "没有可确认的近期任务记录。"
    request = db.execute(
        "SELECT body,reply_to FROM events WHERE s=? AND key=? AND NOT excluded", (run["s"], run["event"])
    ).fetchone()
    if not request:
        return "没有可确认的近期任务记录。"
    info = summary(db, row, public=ref["public"], item=request["reply_to"])
    if info.get("status") == "pending":
        return "刚才的任务还在处理，没有重新执行。"
    if not ref["public"]:
        body = request["body"]
        if projection.status_question(body) or (
            not _CHANNEL_QUERY.fullmatch(body.strip())
            and (info.get("goals") or row["reason"] == "create" and row["state"] == "committed")
        ):
            return projection.explain(projection.describe(db, row, info))
        if _CHANNEL_QUERY.fullmatch(body.strip()):
            channels = []
            for step in info["steps"]:
                for attempt_row in step.get("provider_attempts", ()):
                    if label := CHANNELS.get(attempt_row["provider"]):
                        why = WHY.get(
                            attempt_row["detail"],
                            "有返回结果" if attempt_row["detail"] == "ok" else "结果不明",
                        )
                        channels.append(f"{label}（{why}）")
            if channels:
                return "，随后使用".join(dict.fromkeys(channels)) + "。"
            return "刚才没有可核实的外部查询记录。"
    parts = [WHY[c] for c in reasons(info)[:3]]
    if not ref["public"]:
        for step in info.get("steps", []):
            attempts = [a for a in step.get("provider_attempts", ()) if a["provider"] in CHANNELS]
            if len(attempts) > 1 and attempts[0]["detail"] != "ok" and attempts[-1]["detail"] == "ok":
                parts.insert(0, f'{CHANNELS[attempts[0]["provider"]]} 未成功，已从 {CHANNELS[attempts[-1]["provider"]]} 取得结果')
                break
    if info.get("missing_requirements"):
        parts.insert(0, "涉及的功能是" + info["missing_requirements"][0])
    if parts:
        recovered = False
        prior_failure = False
        for step in info.get("steps", []):
            attempts = step.get("provider_attempts", ())
            if step["safe_code"] == "ok" and (
                prior_failure
                or attempts
                and attempts[-1]["detail"] == "ok"
                and any(a["detail"] != "ok" for a in attempts[:-1])
            ):
                recovered = True
            prior_failure = step["safe_code"] != "ok" or any(
                a["provider"] == "local" and a["detail"] != "ok" for a in attempts
            )
        if not info["delivery"].get("failed_reason") and recovered and not prior_failure:
            parts.append("后来拿到了可用材料")
        return "。".join(parts) + "。"
    return {
        "confirmed": "这条回复有微信确认回执。",
        "pending": "这条回复还在等待微信回执。",
        "none": "没有找到这条任务的发送记录。",
    }.get(info["delivery"]["state"], "暂时无法确认投递结果。")
