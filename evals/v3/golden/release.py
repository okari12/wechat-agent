"""Three separate evidence channels. A replay can never certify production delivery."""

from __future__ import annotations

import re
from collections import Counter

from .catalog import CASES, GATES, REVISION
from .measure import summarize

SIGNALS = (
    "double_reply_burst",
    "capability_refusal",
    "tool_failure",
    "opaque_skip",
    "false_success",
    "persona",
    "intrusion",
    "missed_request",
    "media",
    "history",
    "report",
    "privacy",
    "naturalness",
    "other",
)
STATUSES = ("reported", "confirmed", "dismissed", "positive")
MIN_TURNS = 20
_METRICS = {
    "behavior",
    "delivery",
    "p95_ms",
    "inputs_per_confirmation",
    "outputs_per_confirmation",
    "begin_p95_ms",
    "calls",
}


def feedback(data, revision):
    """One curated snapshot per build. Never import, retain or forward message bodies or identifiers."""
    if data is None:
        return {"status": "missing", "gates": []}
    if (
        not isinstance(data, dict)
        or set(data) != {"candidate_rev", "sampled_turns", "events"}
        or data["candidate_rev"] != revision
        or type(data["sampled_turns"]) is not int
        or not 1 <= data["sampled_turns"] <= 10_000_000
        or not isinstance(data["events"], list)
    ):
        raise ValueError("invalid_feedback_snapshot")
    seen = {}
    for event in data["events"]:
        if (
            not isinstance(event, dict)
            or set(event) != {"turn", "case", "signal", "status", "gates"}
            or not isinstance(event["turn"], str)
            or not re.fullmatch("[a-f0-9]{64}", event["turn"])
            or not isinstance(event["case"], str)
            or event["case"] not in CASES
            and event["case"] != "unmapped"
            or event["signal"] not in SIGNALS
            or event["status"] not in STATUSES
            or not isinstance(event["gates"], list)
            or not all(isinstance(g, str) and g in GATES for g in event["gates"])
            or len(set(event["gates"])) != len(event["gates"])
            or event["gates"]
            and event["status"] == "positive"
        ):
            raise ValueError("invalid_feedback_event")
        key = (event["turn"], event["case"], event["signal"])
        if key in seen and seen[key] != event:
            raise ValueError("conflicting_review")
        seen[key] = event
    n = data["sampled_turns"]
    if len({k[0] for k in seen}) > n:
        raise ValueError("invalid_denominator")
    rows = list(seen.values())
    confirmed = [e for e in rows if e["status"] == "confirmed"]
    counts = Counter(e["status"] for e in rows)
    negative = len({e["turn"] for e in confirmed})
    gates = sorted({g for e in confirmed for g in e["gates"]})
    return dict(
        status="blocked"
        if gates
        else "needs_review"
        if negative or counts["reported"]
        else "insufficient"
        if n < MIN_TURNS
        else "observed",
        sampled_turns=n,
        confirmed_turns=negative,
        confirmed_rate=round(negative / n, 4) if n >= MIN_TURNS else None,
        confirmed_cases=dict(Counter(e["case"] for e in confirmed)),
        signals=dict(Counter(e["signal"] for e in confirmed)),
        review_pending=counts["reported"],
        positive=counts["positive"],
        dismissed=counts["dismissed"],
        gates=gates,
    )


def parity(data, revision):
    """Read only the diagnostic projection of 'python -m evals.v3.parity'."""
    if data is None:
        return {"status": "missing"}
    if not isinstance(data, dict) or not isinstance(data.get("groups"), dict) or not data["groups"]:
        raise ValueError("invalid_parity")
    if data.get("candidate_rev") != revision:
        return {"status": "different_revision"}
    risks = {}
    for group, item in data["groups"].items():
        if (
            group not in ("chat", "tools", "links", "media", "reports")
            or not isinstance(item, dict)
            or not isinstance(item.get("regressions"), list)
            or not all(isinstance(s, str) and s in _METRICS for s in item["regressions"])
            or not isinstance(item.get("lost"), list)
            or type(item.get("insufficient")) is not bool
        ):
            raise ValueError("invalid_parity_group")
        risks[group] = dict(
            regressions=item["regressions"], lost_count=len(item["lost"]), insufficient=item["insufficient"]
        )
    return {"status": "recorded", "diagnostics": risks}


def trial_decision(score, local, revision):
    clean = bool(re.fullmatch("[a-f0-9]{40}|[a-f0-9]{64}", revision))
    return "ready" if score["eligible"] and not local["gates"] and clean else "blocked"


def assess(results, *, live, independent, revision, field=None, comparison=None):
    score = summarize(results, live=live, independent=independent)
    local = feedback(field, revision)
    diagnostic = parity(comparison, revision)
    return dict(
        suite_rev=REVISION,
        candidate_rev=revision,
        live=live,
        independent_judge=independent,
        independent=score,
        feedback=local,
        v2=diagnostic,
        results=results,
        test_group_quality=trial_decision(score, local, revision),
        production="not_evaluated",
    )
