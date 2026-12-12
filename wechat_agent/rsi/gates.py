"""Deterministic Risk-Tier Hard Gates and Circuit Breakers for Self-Evolution (M4).

Enforces the 5 mandatory hard gates for Tier 1 autonomous merge:
1. Dual-agent independent approval (Issue review == APPROVE AND PR review == APPROVE).
2. Path whitelist (all changed files strictly Tier 1) AND small blast radius (<= max_diff_lines).
3. Mandatory regression test (at least one `tests/*.py` file changed).
4. Automated verification green (GitHub CI passed AND privacy scan passed).
5. Circuit breakers clear (auto-merge explicitly enabled, VPS rollback sentinel not paused,
   and 24-hour auto-merge count strictly below daily cap).
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from wechat_agent.rsi.diagnosis import classify_risk_tier

DEFAULT_MAX_DIFF_LINES: int = 200
DEFAULT_DAILY_AUTO_MERGE_CAP: int = 2


@dataclass(frozen=True)
class GateEvaluationInput:
    changed_files: tuple[str, ...]
    insertions: int
    deletions: int
    issue_review_decision: str
    pr_review_decision: str
    ci_passed: bool
    privacy_passed: bool
    auto_merge_enabled: bool
    vps_circuit_breaker_paused: bool
    auto_merges_last_24h: int
    max_diff_lines: int = DEFAULT_MAX_DIFF_LINES
    daily_auto_merge_cap: int = DEFAULT_DAILY_AUTO_MERGE_CAP


@dataclass(frozen=True)
class GateVerdict:
    allow_auto_merge: bool
    risk_tier: str
    blocked_reasons: tuple[str, ...]
    hard_reject_pr: bool = False  # True when Tier 3 forbidden path was touched

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowAutoMerge": self.allow_auto_merge,
            "riskTier": self.risk_tier,
            "blockedReasons": list(self.blocked_reasons),
            "hardRejectPr": self.hard_reject_pr,
        }


def evaluate_auto_merge_gates(inp: GateEvaluationInput) -> GateVerdict:
    """Deterministically evaluate all 5 hard gates for autonomous PR merge."""
    tier = classify_risk_tier(inp.changed_files)
    reasons: list[str] = []
    hard_reject = False

    # Tier 3 forbidden paths are ALWAYS hard-rejected immediately
    if tier == "tier3":
        hard_reject = True
        reasons.append("tier3_forbidden_path_touched")

    # Gate 1: Dual-Agent independent approval
    if inp.issue_review_decision.strip().upper() != "APPROVE":
        reasons.append(f"issue_review_not_approved:{inp.issue_review_decision}")
    if inp.pr_review_decision.strip().upper() != "APPROVE":
        reasons.append(f"pr_review_not_approved:{inp.pr_review_decision}")

    # Gate 2: Tier 1 path whitelist + small diff blast radius
    if tier != "tier1":
        reasons.append(f"risk_tier_requires_human:{tier}")
    total_lines = max(0, int(inp.insertions)) + max(0, int(inp.deletions))
    if total_lines > inp.max_diff_lines:
        reasons.append(f"diff_too_large:{total_lines}>{inp.max_diff_lines}")

    # Gate 3: Mandatory regression test in tests/
    has_test = any(
        f.strip().removeprefix("./").startswith("tests/") and f.strip().endswith(".py")
        for f in inp.changed_files
    )
    if not has_test:
        reasons.append("missing_regression_test_in_tests_dir")

    # Gate 4: CI + deterministic privacy scan green
    if not inp.ci_passed:
        reasons.append("ci_not_green")
    if not inp.privacy_passed:
        reasons.append("privacy_scan_failed")

    # Gate 5: Circuit breakers & observation-mode toggle
    if not inp.auto_merge_enabled:
        reasons.append("auto_merge_disabled_observation_mode")
    if inp.vps_circuit_breaker_paused:
        reasons.append("vps_rollback_circuit_breaker_paused")
    if inp.auto_merges_last_24h >= inp.daily_auto_merge_cap:
        reasons.append(f"daily_auto_merge_cap_reached:{inp.auto_merges_last_24h}/{inp.daily_auto_merge_cap}")

    return GateVerdict(
        allow_auto_merge=(len(reasons) == 0),
        risk_tier=tier,
        blocked_reasons=tuple(reasons),
        hard_reject_pr=hard_reject,
    )


class AutoMergeLedger:
    """File-backed 24-hour rolling ledger enforcing the daily auto-merge cap."""

    def __init__(self, state_path: Path) -> None:
        self.state_path = state_path

    def _load(self) -> list[dict[str, Any]]:
        if not self.state_path.is_file():
            return []
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("merges"), list):
                return [m for m in data["merges"] if isinstance(m, dict)]
        except Exception:
            pass
        return []

    def count_last_24h(self, *, now: float | None = None) -> int:
        ts = now if now is not None else time.time()
        cutoff = ts - 86400.0
        return sum(1 for m in self._load() if float(m.get("timestamp") or 0.0) >= cutoff)

    def record_merge(self, *, pr_number: int, draft_id: str, now: float | None = None) -> None:
        ts = now if now is not None else time.time()
        cutoff = ts - 7 * 86400.0  # retain 7 days of audit trail
        entries = [m for m in self._load() if float(m.get("timestamp") or 0.0) >= cutoff]
        entries.append({"pr_number": int(pr_number), "draft_id": str(draft_id), "timestamp": ts})
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(
            json.dumps({"merges": entries}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
