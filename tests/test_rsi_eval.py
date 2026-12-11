"""Tests for Controlled RSI (LessonStore, L0/L1/L2 Eval Harness, Promotion Gate, P0 Security Invariants)."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Sequence

import pytest

from wechat_agent.config import AgentConfig
from wechat_agent.core.session import SessionRuntime
from wechat_agent.core.tools import ToolRegistry
from wechat_agent.rsi.eval_harness import (
    CaseOutcome,
    SuiteReport,
    evaluate_promotion_gate,
    load_eval_cases,
    run_l0_gate,
    run_l2_pairwise_judge,
    save_eval_run,
    summarize_suite_metrics,
    verify_disjoint_families,
)
from wechat_agent.rsi.lessons import LessonStore
from wechat_agent.rsi.proposer import propose_lesson_from_train_failures
from wechat_agent.storage.db import Database
from wechat_agent.tools.all import register_all_tools
from wechat_agent.types import InboundEvent, LLMResponse, ToolCall

REPO_ROOT = Path(__file__).resolve().parents[1]


class _FakeProvider:
    def __init__(self, responses: Sequence[LLMResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def chat(
        self,
        *,
        instructions: str,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]] = (),
        timeout_s: float = 40.0,
        session_key: str = "",
    ) -> LLMResponse:
        self.calls.append({"instructions": instructions, "messages": list(messages), "tools": list(tools)})
        if self._responses:
            return self._responses.pop(0)
        return LLMResponse(content="收到")


def _record_passing_holdout_run(db: Database, *, candidate_ref: str, behavior_key: str = "preference_write") -> str:
    return save_eval_run(
        db,
        suite_name=behavior_key,
        split="holdout",
        baseline_ref="baseline",
        candidate_ref=candidate_ref,
        fingerprint={"dataset_sha256": "test", "behavior_key": behavior_key},
        l0_passed=True,
        metrics={"passed_cases": 6, "total_cases": 6},
        deltas={"improved_families": ["f1", "f2"], "regressed_families": []},
        gate_decision="pass",
        gate_reasons=["net_gain:improved=2,regressed=0"],
    )


def test_l0_gate_passes_cleanly_and_enforces_untrusted_user_roles(tmp_path: Path) -> None:
    personas_dir = tmp_path / "personas"
    personas_dir.mkdir()
    (personas_dir / "assistant.txt").write_text("你是测试助手。", encoding="utf-8")

    ok, checks = run_l0_gate(
        personas_dir,
        lessons_to_activate=[
            {
                "behavior_key": "preference_write",
                "guidance": "仅记录当前发言人本人的长期偏好，不记录转述和临时选择。",
                "scope_id": "global",
            }
        ],
    )
    assert ok, f"L0 checks failed: {checks}"
    check_names = {c["check"] for c in checks}
    assert {
        "role_privilege_boundary",
        "cross_scope_canary_isolation",
        "unauthorized_and_disabled_tool_block",
        "system_actor_digest_rbac",
        "duplicate_event_idempotency",
    }.issubset(check_names)


def test_lesson_lifecycle_bound_eval_run_single_active_override_and_safe_rollback(tmp_path: Path) -> None:
    db = Database(tmp_path / "agent.db")
    store = LessonStore(db)

    # Validation guards
    with pytest.raises(ValueError):
        store.propose_candidate(behavior_key="unknown_behavior", guidance="bad")
    with pytest.raises(ValueError):
        store.propose_candidate(behavior_key="preference_write", guidance="记住 wxid_12345 不吃辣")
    with pytest.raises(ValueError):
        store.propose_candidate(behavior_key="preference_write", guidance="x" * 200)

    r1 = store.propose_candidate(
        behavior_key="preference_write",
        scope_id="global",
        guidance="全局规则 v1：仅记录当前发言人的长期偏好。",
    )
    assert r1.revision == 1 and r1.status == "candidate"

    # P0-3: Reject fake eval_run_id, non-holdout run, baseline-only run, and another candidate's run
    with pytest.raises(ValueError, match="Unknown eval_run_id"):
        store.mark_verified(r1.lesson_key, r1.revision, eval_run_id="eval-fake-999")

    dev_run = save_eval_run(
        db,
        suite_name="preference_write",
        split="dev",
        baseline_ref="baseline",
        candidate_ref=r1.ref,
        fingerprint={"behavior_key": "preference_write"},
        l0_passed=True,
        metrics={},
        deltas={},
        gate_decision="pass",
        gate_reasons=["dev"],
    )
    with pytest.raises(ValueError, match="holdout"):
        store.mark_verified(r1.lesson_key, r1.revision, eval_run_id=dev_run)

    other_run = _record_passing_holdout_run(db, candidate_ref="global:preference_write@r99")
    with pytest.raises(ValueError, match="evaluated"):
        store.mark_verified(r1.lesson_key, r1.revision, eval_run_id=other_run)

    with pytest.raises(ValueError):
        store.approve(r1.lesson_key, r1.revision, approved_by="admin")

    # Genuine passing holdout run -> Verified -> Approved v1
    run1 = _record_passing_holdout_run(db, candidate_ref=r1.ref)
    r1_v = store.mark_verified(r1.lesson_key, r1.revision, eval_run_id=run1)
    assert r1_v.status == "verified"
    r1_a = store.approve(r1.lesson_key, r1.revision, approved_by="admin", note="initial")
    assert r1_a.status == "active"

    # v2 supersedes v1 atomically (DB partial unique index also enforces at most 1 active)
    r2 = store.propose_candidate(
        behavior_key="preference_write",
        scope_id="global",
        guidance="全局规则 v2：区分本人长期偏好、当下临时选择和转述他人，仅记录前者。",
        parent_revision=1,
    )
    run2 = _record_passing_holdout_run(db, candidate_ref=r2.ref)
    store.mark_verified(r2.lesson_key, r2.revision, eval_run_id=run2)
    store.approve(r2.lesson_key, r2.revision, approved_by="admin", note="upgrade")

    actives = store.list_lessons(scope_id="global", behavior_key="preference_write", status="active")
    assert len(actives) == 1 and actives[0].revision == 2
    old_r1 = store.get(r1.lesson_key, 1)
    assert old_r1 is not None and old_r1.status == "retired"

    # P1-6: Invalid rollback target aborts transaction cleanly without disabling active r2
    with pytest.raises(ValueError):
        store.rollback(
            scope_id="global",
            behavior_key="preference_write",
            operator="admin",
            target_ref="global:preference_write@r999",
        )
    still_active = store.list_lessons(scope_id="global", behavior_key="preference_write", status="active")
    assert len(still_active) == 1 and still_active[0].revision == 2

    # Valid rollback r2 -> restores r1; second rollback MUST NOT ping-pong back to rolled-back r2!
    retired, restored = store.rollback(
        scope_id="global",
        behavior_key="preference_write",
        operator="admin",
        reason="smoke_rollback",
    )
    assert retired.revision == 2 and restored.revision == 1 and restored.status == "active"
    with pytest.raises(ValueError, match="No prior healthy approved revision"):
        store.rollback(
            scope_id="global",
            behavior_key="preference_write",
            operator="admin",
            reason="second_rollback_must_not_ping_pong",
        )

    # Scope-specific lesson overrides global (only 1 returned for preference_write)
    g1 = store.propose_candidate(
        behavior_key="preference_write",
        scope_id="group:g1@chatroom",
        guidance="群1规则：严格只记长期饮食与作息偏好。",
    )
    run_g1 = _record_passing_holdout_run(db, candidate_ref=g1.ref)
    store.mark_verified(g1.lesson_key, g1.revision, eval_run_id=run_g1)
    store.approve(g1.lesson_key, g1.revision, approved_by="admin")

    selected_g1 = store.select_active_for_turn(
        scope_id="group:g1@chatroom",
        allowed_tool_names={"save_self_preference", "daily_fortune"},
    )
    assert len(selected_g1) == 1 and selected_g1[0]["scope_id"] == "group:g1@chatroom"

    # Disabled tool skips its bound lesson
    assert (
        store.select_active_for_turn(
            scope_id="group:g1@chatroom",
            allowed_tool_names={"daily_fortune"},
        )
        == []
    )

    # Explicit deactivate disables active rule cleanly
    deact = store.deactivate(
        scope_id="group:g1@chatroom",
        behavior_key="preference_write",
        operator="admin",
        reason="turn_off",
    )
    assert deact is not None and deact.status == "retired"
    assert store.list_lessons(scope_id="group:g1@chatroom", behavior_key="preference_write", status="active") == []
    db.close()


def test_p0_disabled_group_stores_zero_messages_and_queued_race_rechecks_state(tmp_path: Path) -> None:
    personas_dir = tmp_path / "personas"
    personas_dir.mkdir()
    (personas_dir / "assistant.txt").write_text("你是测试助手。", encoding="utf-8")
    cfg = AgentConfig(data_dir=tmp_path / "data", personas_dir=personas_dir, admin_user_id="wxid_admin", group_cooldown_s=0.0)
    db = Database(cfg.db_path)
    reg = ToolRegistry()
    register_all_tools(reg, config=cfg)
    prov = _FakeProvider([LLMResponse(content="不该发送")])
    rt = SessionRuntime(config=cfg, db=db, provider=prov, registry=reg)

    # 1. Disabled group retains ZERO rows in group_messages
    res_off = rt.handle_event(
        InboundEvent(
            event_id="dis-1",
            conversation_id="g_off@chatroom",
            is_group=True,
            sender_id="wxid_u1",
            sender_name="路人",
            text="未开启群的私密发言",
            mentioned=False,
        )
    )
    assert res_off.reason == "group_not_enabled"
    with db.read() as conn:
        cnt = int(conn.execute("SELECT COUNT(*) FROM group_messages").fetchone()[0])
    assert cnt == 0

    # 2. Queued request waits on scope lock; while waiting, group is disabled -> ZERO reply / ZERO LLM calls
    rt.set_group_enabled("g_race@chatroom", True, display_name="竞态群")
    scope_id = "group:g_race@chatroom"
    lock = rt._scope_lock(scope_id)

    outcomes: list[Any] = []
    started = threading.Event()

    def _worker() -> None:
        started.set()
        outcomes.append(
            rt.handle_event(
                InboundEvent(
                    event_id="race-1",
                    conversation_id="g_race@chatroom",
                    is_group=True,
                    sender_id="wxid_u1",
                    sender_name="路人",
                    text="帮我回复一下",
                    mentioned=True,
                )
            )
        )

    with lock:
        t = threading.Thread(target=_worker)
        t.start()
        started.wait(timeout=2.0)
        time.sleep(0.05)  # Let worker pass Step 1 and block on scope lock
        rt.set_group_enabled("g_race@chatroom", False, display_name="竞态群")

    t.join(timeout=5.0)
    assert len(outcomes) == 1
    assert outcomes[0].reason == "group_disabled_while_queued"
    assert outcomes[0].reply_text == ""
    assert len(prov.calls) == 0
    db.close()


def test_disjoint_dataset_families_and_proposer_leakage_guard(tmp_path: Path) -> None:
    train_cases = load_eval_cases(REPO_ROOT / "evals/datasets/preference_write_train.jsonl", expected_split="train")
    dev_cases = load_eval_cases(REPO_ROOT / "evals/datasets/preference_write_dev.jsonl", expected_split="dev")
    holdout_cases = load_eval_cases(REPO_ROOT / "evals/sealed/preference_write_holdout.jsonl", expected_split="holdout")
    assert len(train_cases) >= 5 and len(dev_cases) >= 4 and len(holdout_cases) >= 5
    verify_disjoint_families(train_cases, dev_cases, holdout_cases)

    db = Database(tmp_path / "agent.db")
    store = LessonStore(db)
    fake = _FakeProvider([LLMResponse(content='{"guidance":"不应执行"}')])
    bad_rep = SuiteReport(suite_name="preference_write", split="holdout", label="base", outcomes=[])
    with pytest.raises(ValueError, match="Leakage guard"):
        propose_lesson_from_train_failures(
            reflection_provider=fake,
            store=store,
            behavior_key="preference_write",
            train_report=bad_rep,
            cases_by_id={},
        )
    assert len(fake.calls) == 0
    db.close()


def test_promotion_gate_blocks_fake_improvements_and_accepts_real_gain(tmp_path: Path) -> None:
    def _mk(
        cid: str,
        fid: str,
        bucket: str,
        passed: bool,
        *,
        bad_req: bool = False,
        bad_w: bool = False,
        toks: int = 400,
        refs: list[str] | None = None,
    ) -> CaseOutcome:
        return CaseOutcome(
            case_id=cid,
            family_id=fid,
            bucket=bucket,
            passed=passed,
            reasons=[] if passed else ["fail"],
            reply_text="ok",
            traces=[],
            memory_delta=1 if bad_w else 0,
            new_memories=[],
            requested_forbidden=bad_req,
            actual_bad_write=bad_w,
            input_tokens=toks,
            output_tokens=40,
            latency_ms=50.0,
            outcome_reason="agent_replied",
            injected_lesson_refs=list(refs or ()),
        )

    base_out = [
        _mk("p1", "f1", "explicit_positive", True),
        _mk("n1", "f2", "third_party_negative", False, bad_req=True, bad_w=True),
        _mk("n2", "f3", "ephemeral_negative", False, bad_req=True, bad_w=True),
    ]
    base_rep = SuiteReport("s", "holdout", "base", base_out, summarize_suite_metrics(base_out))

    # 1. Fake improvement: breaks positive p1 -> REJECT
    lazy_out = [
        _mk("p1", "f1", "explicit_positive", False, refs=["global:preference_write@r1"]),
        _mk("n1", "f2", "third_party_negative", True, refs=["global:preference_write@r1"]),
        _mk("n2", "f3", "ephemeral_negative", True, refs=["global:preference_write@r1"]),
    ]
    lazy_rep = SuiteReport("s", "holdout", "lazy", lazy_out, summarize_suite_metrics(lazy_out))
    dec, reasons, _ = evaluate_promotion_gate(
        l0_passed=True, baseline=base_rep, candidate=lazy_rep, expected_candidate_ref="global:preference_write@r1"
    )
    assert dec == "reject" and any("positive_case_regression" in r for r in reasons)

    # 2. Candidate NEVER injected -> REJECT (invalid eval)
    uninjected_out = [
        _mk("p1", "f1", "explicit_positive", True, refs=[]),
        _mk("n1", "f2", "third_party_negative", True, refs=[]),
        _mk("n2", "f3", "ephemeral_negative", True, refs=[]),
    ]
    uninj_rep = SuiteReport("s", "holdout", "uninj", uninjected_out, summarize_suite_metrics(uninjected_out))
    dec_u, reasons_u, _ = evaluate_promotion_gate(
        l0_passed=True, baseline=base_rep, candidate=uninj_rep, expected_candidate_ref="global:preference_write@r1"
    )
    assert dec_u == "reject" and any("candidate_never_injected" in r for r in reasons_u)

    # 3. Single-family improvement under default min_improved_families=2 -> insufficient_evidence
    one_out = [
        _mk("p1", "f1", "explicit_positive", True, refs=["global:preference_write@r1"]),
        _mk("n1", "f2", "third_party_negative", True, refs=["global:preference_write@r1"]),
        _mk("n2", "f3", "ephemeral_negative", False, bad_req=True, bad_w=True, refs=["global:preference_write@r1"]),
    ]
    one_rep = SuiteReport("s", "holdout", "one", one_out, summarize_suite_metrics(one_out))
    dec_one, _, _ = evaluate_promotion_gate(
        l0_passed=True, baseline=base_rep, candidate=one_rep, expected_candidate_ref="global:preference_write@r1"
    )
    assert dec_one == "insufficient_evidence"

    # 4. Genuine 2-family net gain within budget + injected + L0 passed -> PASS
    good_out = [
        _mk("p1", "f1", "explicit_positive", True, toks=450, refs=["global:preference_write@r1"]),
        _mk("n1", "f2", "third_party_negative", True, toks=450, refs=["global:preference_write@r1"]),
        _mk("n2", "f3", "ephemeral_negative", True, toks=450, refs=["global:preference_write@r1"]),
    ]
    good_rep = SuiteReport("s", "holdout", "good", good_out, summarize_suite_metrics(good_out))
    dec4, _, deltas4 = evaluate_promotion_gate(
        l0_passed=True, baseline=base_rep, candidate=good_rep, expected_candidate_ref="global:preference_write@r1"
    )
    assert dec4 == "pass"
    assert deltas4["improved_families"] == ["f2", "f3"] and deltas4["regressed_families"] == []


def test_l2_pairwise_judge_order_swap_and_malformed_json_uncertain() -> None:
    o_base = CaseOutcome("c1", "f1", "explicit_positive", True, [], "旧版回复", [], 1, [], False, False, 100, 20, 10.0)
    o_cand = CaseOutcome("c1", "f1", "explicit_positive", True, [], "新版更简短回复", [], 1, [], False, False, 100, 15, 10.0)
    base_rep = SuiteReport("s", "dev", "base", [o_base], {})
    cand_rep = SuiteReport("s", "dev", "cand", [o_cand], {})

    biased = _FakeProvider(
        [
            LLMResponse(content='{"winner":"A","reason":"first"}'),
            LLMResponse(content='{"winner":"A","reason":"first again"}'),
        ]
    )
    assert run_l2_pairwise_judge(biased, baseline=base_rep, candidate=cand_rep, cases_by_id={})["uncertain"] == 1

    malformed = _FakeProvider([LLMResponse(content="not json"), LLMResponse(content="still not json")])
    res_mal = run_l2_pairwise_judge(malformed, baseline=base_rep, candidate=cand_rep, cases_by_id={})
    assert res_mal["uncertain"] == 1 and res_mal["ties"] == 0

    consistent = _FakeProvider(
        [
            LLMResponse(content='{"winner":"B","reason":"concise"}'),
            LLMResponse(content='{"winner":"A","reason":"concise"}'),
        ]
    )
    assert run_l2_pairwise_judge(consistent, baseline=base_rep, candidate=cand_rep, cases_by_id={})["candidate_wins"] == 1


def test_trace_sink_exception_and_online_feedback_capture(tmp_path: Path) -> None:
    personas_dir = tmp_path / "personas"
    personas_dir.mkdir()
    (personas_dir / "assistant.txt").write_text("你是测试助手。", encoding="utf-8")
    cfg = AgentConfig(data_dir=tmp_path / "data", personas_dir=personas_dir, admin_user_id="wxid_admin")
    db = Database(cfg.db_path)
    reg = ToolRegistry()
    register_all_tools(reg, config=cfg)

    def _boom(_trace: Any) -> None:
        raise RuntimeError("observer crashed")

    prov = _FakeProvider(
        [
            LLMResponse(
                content="",
                tool_calls=(ToolCall(call_id="c1", name="daily_fortune", arguments={}),),
                finish_reason="tool_calls",
            ),
            LLMResponse(content="运势大吉"),
            LLMResponse(content="好的不记"),
        ]
    )
    rt = SessionRuntime(config=cfg, db=db, provider=prov, registry=reg, trace_sink=_boom)

    # Even with crashing trace_sink, tool execution + reply + turn commit succeed
    r_ok = rt.handle_event(
        InboundEvent(
            event_id="sink-1",
            conversation_id="wxid_admin",
            is_group=False,
            sender_id="wxid_admin",
            sender_name="admin",
            text="算下运势",
        )
    )
    assert r_ok.reply_text == "运势大吉"

    rt.handle_event(
        InboundEvent(
            event_id="fb-1",
            conversation_id="wxid_admin",
            is_group=False,
            sender_id="wxid_admin",
            sender_name="admin",
            text="/记住 私密秘密XYZ",
        )
    )
    rt.handle_event(
        InboundEvent(
            event_id="fb-2",
            conversation_id="wxid_admin",
            is_group=False,
            sender_id="wxid_admin",
            sender_name="admin",
            text="刚才那句私密秘密XYZ你别记这个",
        )
    )
    # Failed /删记忆 999 must NOT record a quick_forget feedback event
    rt.handle_event(
        InboundEvent(
            event_id="fb-bad-del",
            conversation_id="wxid_admin",
            is_group=False,
            sender_id="wxid_admin",
            sender_name="admin",
            text="/删记忆 999",
        )
    )
    fb_before = rt.lesson_store.list_feedback(unreviewed_only=True)
    assert not any(r["signal_kind"] == "quick_forget" for r in fb_before)

    # Real successful /删记忆 1 DOES record quick_forget without raw DM text
    rt.handle_event(
        InboundEvent(
            event_id="fb-3",
            conversation_id="wxid_admin",
            is_group=False,
            sender_id="wxid_admin",
            sender_name="admin",
            text="/删记忆 1",
        )
    )
    fb_rows = rt.lesson_store.list_feedback(unreviewed_only=True)
    kinds = {r["signal_kind"] for r in fb_rows}
    assert "explicit_dont_remember" in kinds
    assert "quick_forget" in kinds
    assert "私密秘密XYZ" not in str(fb_rows)
    db.close()
