"""Tests for M3 (Herdr Dual-Agent Orchestrator) and M4 (Tier 1 Hard Gates & Circuit Breakers)."""

from __future__ import annotations

import importlib.util
import sys
import time
from pathlib import Path
from typing import Any

from wechat_agent.rsi.gates import (
    AutoMergeLedger,
    GateEvaluationInput,
    evaluate_auto_merge_gates,
)


def _load_daemon_module():
    script_path = Path(__file__).resolve().parent.parent / "scripts" / "evolution_daemon.py"
    spec = importlib.util.spec_from_file_location("evolution_daemon", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["evolution_daemon"] = mod
    spec.loader.exec_module(mod)
    return mod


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
    v_cap = evaluate_auto_merge_gates(GateEvaluationInput(**{**base_kw, "auto_merges_last_24h": ledger.count_last_24h(now=now)}))
    assert any(r.startswith("daily_auto_merge_cap_reached:") for r in v_cap.blocked_reasons)


class _FakeVPS:
    def __init__(self, drafts: list[dict[str, Any]], *, cb_paused: bool = False) -> None:
        self.drafts = list(drafts)
        self.cb_paused = cb_paused
        self.updates: list[tuple[str, dict[str, Any]]] = []
        self.notifications: list[str] = []
        self.diagnosed = 0

    def get_status(self) -> dict[str, Any]:
        return {"ok": True, "circuitBreaker": {"paused": self.cb_paused}}

    def list_drafts(self, *, status: str = "pending_review", limit: int = 10) -> list[dict[str, Any]]:
        return self.drafts[:limit]

    def trigger_diagnosis(self, *, limit: int = 20) -> dict[str, Any]:
        self.diagnosed += 1
        return {"ok": True, "signalsReviewed": 0}

    def update_draft(self, draft_id: str, **fields: Any) -> dict[str, Any]:
        self.updates.append((draft_id, fields))
        return {"ok": True}

    def notify_admin(self, text: str) -> dict[str, Any]:
        self.notifications.append(text)
        return {"ok": True}


class _FakeHerdr:
    def __init__(self, scripted_outputs: list[dict[str, Any]]) -> None:
        self._outputs = list(scripted_outputs)
        self.started_agents: list[tuple[str, bool]] = []
        self.prompts: list[tuple[str, str]] = []

    def ensure_agent(self, *, name: str, kind: str, cwd: Path, read_only: bool = False) -> None:
        self.started_agents.append((name, read_only))

    def prompt_for_json(self, *, name: str, prompt: str, result_path: Path, timeout_ms: int) -> dict[str, Any]:
        self.prompts.append((name, prompt))
        return self._outputs.pop(0)


class _FakeGitGH:
    def __init__(
        self,
        *,
        changed_files: tuple[str, ...] = ("wechat_agent/tools/core_primitives.py", "tests/test_fix.py"),
        insertions: int = 20,
        deletions: int = 4,
        pytest_ok: bool = True,
        privacy_ok: bool = True,
        ci_passed: bool = True,
    ) -> None:
        self.changed_files = changed_files
        self.insertions = insertions
        self.deletions = deletions
        self.pytest_ok = pytest_ok
        self.privacy_ok = privacy_ok
        self.ci_passed = ci_passed
        self.issues_created: list[dict[str, Any]] = []
        self.prs_opened: list[dict[str, Any]] = []
        self.pr_updates: list[str] = []
        self.pr_comments: list[str] = []
        self.merged_prs: list[int] = []
        self.worktrees_created: list[str] = []
        self.worktrees_removed: list[str] = []

    def create_issue(self, *, title: str, body: str, labels: list[str]) -> tuple[int, str]:
        self.issues_created.append({"title": title, "body": body, "labels": labels})
        return 42, "https://github.com/okari12/wechat-agent/issues/42"

    def create_worktree(self, *, branch: str, worktree_dir: Path) -> None:
        self.worktrees_created.append(branch)

    def remove_worktree(self, *, worktree_dir: Path) -> None:
        self.worktrees_removed.append(str(worktree_dir))

    def inspect_worktree_diff(self, *, worktree_dir: Path) -> tuple[tuple[str, ...], int, int, str]:
        return self.changed_files, self.insertions, self.deletions, "+fixed\n-old"

    def run_worktree_verification(self, *, worktree_dir: Path) -> tuple[bool, bool, str]:
        return self.pytest_ok, self.privacy_ok, "57 passed in 1.2s"

    def commit_push_and_open_pr(
        self, *, worktree_dir: Path, branch: str, commit_msg: str, pr_title: str, pr_body: str
    ) -> tuple[int, str]:
        self.prs_opened.append({"branch": branch, "title": pr_title})
        return 101, "https://github.com/okari12/wechat-agent/pull/101"

    def commit_and_push_update(self, *, worktree_dir: Path, branch: str, commit_msg: str) -> None:
        self.pr_updates.append(commit_msg)

    def check_pr_ci(self, *, pr_number: int) -> bool:
        return self.ci_passed

    def comment_pr(self, *, pr_number: int, body: str) -> None:
        self.pr_comments.append(body)

    def merge_pr(self, *, pr_number: int) -> None:
        self.merged_prs.append(pr_number)


def test_orchestrator_tier1_auto_merge_and_review_retry(tmp_path: Path) -> None:
    mod = _load_daemon_module()
    draft = {
        "draftId": "draft-001",
        "title": "Fix year display in search_history",
        "summary": "Include year in earliest_time formatting.",
        "suspectedFiles": ["wechat_agent/tools/core_primitives.py"],
    }
    vps = _FakeVPS([draft])
    # Round 1 PR review requests changes; Round 2 approves!
    herdr = _FakeHerdr(
        [
            {
                "decision": "APPROVE",
                "reason": "Valid deterministic bug",
                "issue_title": "Include year in search_history earliest_time",
                "issue_body": "Format earliest_time with YYYY-MM-DD HH:MM in UTC+8.",
                "suspected_files": ["wechat_agent/tools/core_primitives.py"],
            },
            {"summary": "Added year formatting and test", "root_cause": "Missing %Y", "tests_added": ["test_year"]},
            {"decision": "CHANGES_REQUESTED", "summary": "Also test cross-year edge case", "findings": ["Add Dec 31 test"]},
            {"summary": "Added cross-year assertion", "root_cause": "Missing edge test", "tests_added": ["test_year"]},
            {"decision": "APPROVE", "summary": "Clean minimal TDD fix", "findings": []},
        ]
    )
    git_gh = _FakeGitGH()
    ledger = AutoMergeLedger(tmp_path / "ledger.json")
    cfg = mod.DaemonConfig(
        vps_url="http://localhost:8787",
        agent_token="tok",
        repo_dir=tmp_path,
        auto_merge_enabled=True,
        ledger_path=tmp_path / "ledger.json",
    )
    orch = mod.EvolutionOrchestrator(config=cfg, vps=vps, herdr=herdr, git_gh=git_gh, ledger=ledger)

    res = orch.run_once(trigger_diagnose=True, max_drafts=1)
    assert len(res) == 1
    assert res[0]["outcome"] == "auto_merged"
    assert git_gh.merged_prs == [101]
    assert len(git_gh.pr_updates) == 1  # Round 2 fix pushed!
    assert len(git_gh.worktrees_removed) == 1  # Worktree cleaned up!
    assert ledger.count_last_24h() == 1
    assert any("已自动合并 PR #101" in n for n in vps.notifications)


def test_orchestrator_blocks_privacy_leak_before_github_issue(tmp_path: Path) -> None:
    mod = _load_daemon_module()
    draft = {"draftId": "draft-leak", "title": "Bug", "summary": "Bug"}
    vps = _FakeVPS([draft])
    herdr = _FakeHerdr(
        [
            {
                "decision": "APPROVE",
                "reason": "ok",
                "issue_title": "Fix bug for wxid_admin",  # Strict issue mode MUST block ANY wxid!
                "issue_body": "Details",
                "suspected_files": ["wechat_agent/tools/core_primitives.py"],
            }
        ]
    )
    git_gh = _FakeGitGH()
    cfg = mod.DaemonConfig(vps_url="http://localhost:8787", agent_token="tok", repo_dir=tmp_path, auto_merge_enabled=True)
    orch = mod.EvolutionOrchestrator(config=cfg, vps=vps, herdr=herdr, git_gh=git_gh, ledger=AutoMergeLedger(tmp_path / "l.json"))

    res = orch.process_draft(draft)
    assert res["outcome"] == "privacy_blocked_issue"
    assert git_gh.issues_created == []  # Never leaked to public GitHub!
    assert any("脱敏兜底拦截" in n for n in vps.notifications)


def test_orchestrator_blocks_tier3_worktree_edit_and_pauses_tier2_for_human(tmp_path: Path) -> None:
    mod = _load_daemon_module()
    draft = {
        "draftId": "draft-t3",
        "title": "Fix core",
        "summary": "Fix",
        "suspectedFiles": ["wechat_agent/tools/core_primitives.py"],
    }

    # Case 1: Coder secretly tries to edit Tier 3 file (.github/workflows/ci.yml) -> hard blocked before PR!
    vps1 = _FakeVPS([draft])
    herdr1 = _FakeHerdr(
        [
            {
                "decision": "APPROVE",
                "reason": "ok",
                "issue_title": "Fix tool bug",
                "issue_body": "Repro details",
                "suspected_files": ["wechat_agent/tools/core_primitives.py"],
            },
            {"summary": "Edited workflow"},
        ]
    )
    git_gh1 = _FakeGitGH(changed_files=(".github/workflows/ci.yml", "tests/test_x.py"))
    cfg = mod.DaemonConfig(vps_url="http://localhost:8787", agent_token="tok", repo_dir=tmp_path, auto_merge_enabled=True)
    orch1 = mod.EvolutionOrchestrator(config=cfg, vps=vps1, herdr=herdr1, git_gh=git_gh1, ledger=AutoMergeLedger(tmp_path / "l1.json"))
    r1 = orch1.process_draft(draft)
    assert r1["outcome"] == "blocked_tier3_diff"
    assert git_gh1.prs_opened == []
    assert len(git_gh1.worktrees_removed) == 1

    # Case 2: Tier 2 file (session.py) -> PR opened & reviewed, paused for human Merge via WeChat!
    vps2 = _FakeVPS([draft])
    herdr2 = _FakeHerdr(
        [
            {
                "decision": "APPROVE",
                "reason": "ok",
                "issue_title": "Fix session lock bug",
                "issue_body": "Repro details",
                "suspected_files": ["wechat_agent/core/session.py"],
            },
            {"summary": "Fixed session lock"},
            {"decision": "APPROVE", "summary": "Looks safe", "findings": []},
        ]
    )
    git_gh2 = _FakeGitGH(changed_files=("wechat_agent/core/session.py", "tests/test_session_runtime.py"))
    orch2 = mod.EvolutionOrchestrator(config=cfg, vps=vps2, herdr=herdr2, git_gh=git_gh2, ledger=AutoMergeLedger(tmp_path / "l2.json"))
    r2 = orch2.process_draft(draft)
    assert r2["outcome"] == "awaiting_human_merge"
    assert git_gh2.merged_prs == []
    assert any("等你确认合并" in n for n in vps2.notifications)


def test_extract_last_json_dict_handles_tui_soft_wrapped_json() -> None:
    mod = _load_daemon_module()
    tui_scrollback = (
        'Prompt example: {"decision": "APPROVE", "reason": "placeholder"}\n'
        '⏺ {"decision": "REJECT", "reason": "该缺陷已在 feb2be3\n'
        '  中修复，不应重复开单。", "issue_title": "", "issue_body": "",\n'
        '  "suspected_files": ["wechat_agent/tools/core_primitives.py"]}\n'
        "✻ Cooked for 1m 3s\n"
    )
    parsed = mod._extract_last_json_dict(tui_scrollback)
    assert parsed is not None
    assert parsed["decision"] == "REJECT"
    assert "feb2be3" in parsed["reason"]
    assert parsed["suspected_files"] == ["wechat_agent/tools/core_primitives.py"]
