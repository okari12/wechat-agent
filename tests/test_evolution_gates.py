"""Tests for Tier 1–3 deterministic hard gates and 24-hour auto-merge circuit breakers."""

from __future__ import annotations

from pathlib import Path

from wechat_agent.rsi.gates import (
    AutoMergeLedger,
    GateEvaluationInput,
    evaluate_auto_merge_gates,
)


def test_five_hard_gates_and_auto_merge_ledger(tmp_path: Path) -> None:
    base_kw = dict(
        changed_files=("wechat_agent/tools/core_primitives.py", "tests/test_tz.py"),
        insertions=25,
        deletions=5,
        issue_review_decision="APPROVE",
        pr_review_decision="APPROVE",
        ci_passed=True,
        privacy_passed=True,
        auto_merge_enabled=True,
        vps_circuit_breaker_paused=False,
        auto_merges_last_24h=0,
    )

    # All 5 gates green -> auto-merge allowed
    v_ok = evaluate_auto_merge_gates(GateEvaluationInput(**base_kw))
    assert v_ok.allow_auto_merge is True
    assert v_ok.risk_tier == "tier1"
    assert v_ok.blocked_reasons == ()

    # Observation mode blocks auto-merge
    v_obs = evaluate_auto_merge_gates(GateEvaluationInput(**{**base_kw, "auto_merge_enabled": False}))
    assert v_obs.allow_auto_merge is False
    assert "auto_merge_disabled_observation_mode" in v_obs.blocked_reasons

    # Tier 2 file blocks auto-merge
    v_t2 = evaluate_auto_merge_gates(
        GateEvaluationInput(**{**base_kw, "changed_files": ("wechat_agent/core/session.py", "tests/test_s.py")})
    )
    assert v_t2.allow_auto_merge is False
    assert v_t2.risk_tier == "tier2"
    assert not v_t2.hard_reject_pr

    # Tier 3 forbidden file sets hard_reject_pr=True
    v_t3 = evaluate_auto_merge_gates(
        GateEvaluationInput(**{**base_kw, "changed_files": ("CLAUDE.md", "tests/test_x.py")})
    )
    assert v_t3.allow_auto_merge is False
    assert v_t3.hard_reject_pr is True
    assert "tier3_forbidden_path_touched" in v_t3.blocked_reasons

    # Missing regression test blocks auto-merge
    v_notest = evaluate_auto_merge_gates(
        GateEvaluationInput(**{**base_kw, "changed_files": ("wechat_agent/tools/core_primitives.py",)})
    )
    assert "missing_regression_test_in_tests_dir" in v_notest.blocked_reasons

    # Oversized diff (>200 lines) blocks auto-merge
    v_big = evaluate_auto_merge_gates(GateEvaluationInput(**{**base_kw, "insertions": 160, "deletions": 60}))
    assert any(r.startswith("diff_too_large:") for r in v_big.blocked_reasons)

    # VPS rollback circuit breaker blocks auto-merge
    v_cb = evaluate_auto_merge_gates(GateEvaluationInput(**{**base_kw, "vps_circuit_breaker_paused": True}))
    assert "vps_rollback_circuit_breaker_paused" in v_cb.blocked_reasons

    # Rolling 24h ledger enforces daily cap
    ledger = AutoMergeLedger(tmp_path / "ledger.json")
    now = 1_800_000_000.0
    ledger.record_merge(pr_number=1, draft_id="d1", now=now - 90_000.0)  # >24h ago (expired)
    ledger.record_merge(pr_number=2, draft_id="d2", now=now - 3600.0)
    ledger.record_merge(pr_number=3, draft_id="d3", now=now - 600.0)
    assert ledger.count_last_24h(now=now) == 2
    v_cap = evaluate_auto_merge_gates(
        GateEvaluationInput(**{**base_kw, "auto_merges_last_24h": ledger.count_last_24h(now=now)})
    )
    assert any(r.startswith("daily_auto_merge_cap_reached:") for r in v_cap.blocked_reasons)
