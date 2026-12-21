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
    return {
        "status": "blocked"
        if gates
        else "needs_review"
        if negative or counts["reported"]
        else "insufficient"
        if n < MIN_TURNS
        else "observed",
        "sampled_turns": n,
        "confirmed_turns": negative,
        "confirmed_rate": round(negative / n, 4) if n >= MIN_TURNS else None,
        "confirmed_cases": dict(Counter(e["case"] for e in confirmed)),
        "signals": dict(Counter(e["signal"] for e in confirmed)),
        "review_pending": counts["reported"],
        "positive": counts["positive"],
        "dismissed": counts["dismissed"],
        "gates": gates,
    }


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
        risks[group] = {
            "regressions": item["regressions"], "lost_count": len(item["lost"]), "insufficient": item["insufficient"]
        }
    return {"status": "recorded", "diagnostics": risks}


def fixed_checks(report, revision, executor="planner"):
    """Probe specific action paths that a free candidate can avoid. No second judge is expected."""
    if report is None:
        return {"status": "missing", "blocked": sorted(CASES), "gates": []}
    if (
        report["candidate_rev"] != revision
        or report.get("executor","planner")!=executor
        or report["suite_rev"] != REVISION
        or report["live"] is not False
        or report["independent_judge"] is not False
    ):
        raise ValueError("incompatible_fixed_replay")
    results = report["results"]
    summary = summarize(results)
    blocked = set(summary["missing"])
    for row in results:
        case = CASES[row["key"]]
        expected = ["vision_judge_missing" if case.visual else "judge_missing"]
        if case.form == "silence":
            valid = row["status"] == "pass" and row["score"] == 100 and not row["pending"]
        else:
            valid = row["status"] == "pending" and row["score"] is None and row["pending"] == expected
        if not valid or row["violations"] or row["failures"]:
            blocked.add(case.key)
    return {"status": "blocked" if blocked else "clear", "blocked": sorted(blocked), "gates": summary["gates"]}


def trial_decision(score, local, revision, fixed):
    clean = bool(re.fullmatch("[a-f0-9]{40}|[a-f0-9]{64}", revision))
    return "ready" if score["eligible"] and not local["gates"] and clean and fixed["status"] == "clear" else "blocked"


def assess(results, *, live, independent, revision, field=None, comparison=None, fixed=None, executor="planner"):
    score = summarize(results, live=live, independent=independent)
    local = feedback(field, revision)
    diagnostic = parity(comparison, revision)
    checks = fixed_checks(fixed, revision, executor)
    return {
        "executor": executor,
        "suite_rev": REVISION,
        "candidate_rev": revision,
        "live": live,
        "independent_judge": independent,
        "independent": score,
        "feedback": local,
        "v2": diagnostic,
        "results": results,
        "fixed": checks,
        "test_group_quality": trial_decision(score, local, revision, checks),
        "production": "not_evaluated",
    }


def reassess(report, *, fixed=None, field=None, comparison=None):
    """Join verified packets after the fact without mutating the evidence or erasing a veto."""
    revision = report["candidate_rev"]
    checks = report.get("fixed", fixed_checks(None, revision))
    if fixed is not None:
        if not report["live"] or checks["status"] != "missing":
            raise ValueError("cannot_replace_fixed_replay")
        checks = fixed_checks(fixed, revision, report.get("executor","planner"))
    original = report["feedback"]
    local = feedback(field, revision) if field is not None else original
    if not set(original["gates"]).issubset(local["gates"]):
        raise ValueError("cannot_erase_confirmed_gate")
    return dict(
        report,
        feedback=local,
        fixed=checks,
        v2=parity(comparison, revision) if comparison is not None else report["v2"],
        test_group_quality=trial_decision(report["independent"], local, revision, checks),
    )


def decision_view(report):
    """Keep trial eligibility, tested paths and the two diagnostic channels distinct."""
    candidate = report["independent"]
    fixed = report["fixed"]
    count = None
    if report["live"] and report["independent_judge"] and fixed["status"] != "missing":
        blocked = {CASES[key].family for key in fixed["blocked"]}
        count = sum(state == "pass" and group not in blocked for group, state in candidate["families"].items())
    return {
        "candidate_rev": report["candidate_rev"],
        "executor": report.get("executor","planner"),
        "suite_rev": report["suite_rev"],
        "test_group_quality": report["test_group_quality"],
        "production": report["production"],
        "groups_clear": count,
        "groups_total": len(candidate["families"]),
        "live": report["live"],
        "candidate": candidate,
        "fixed": fixed if report["live"] else None,
        "feedback": report["feedback"],
        "v2": report["v2"],
    }
