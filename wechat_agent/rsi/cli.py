"""Offline controlled RSI & Eval management CLI (NEVER exposed inside group chat ToolRegistry)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from wechat_agent.config import AgentConfig
from wechat_agent.providers.codex_responses import CodexResponsesProvider
from wechat_agent.providers.openai_compat import OpenAICompatProvider
from wechat_agent.rsi.eval_harness import (
    compute_dataset_fingerprint,
    evaluate_promotion_gate,
    load_eval_cases,
    run_l0_gate,
    run_l1_suite,
    run_l2_pairwise_judge,
    save_eval_run,
    verify_disjoint_families,
)
from wechat_agent.rsi.lessons import LessonStore
from wechat_agent.rsi.proposer import propose_lesson_from_train_failures
from wechat_agent.storage.db import Database


def _build_provider(cfg: AgentConfig) -> Any:
    if cfg.provider == "openai_compat":
        return OpenAICompatProvider(
            base_url=cfg.openai_base_url,
            api_key=cfg.openai_api_key,
            model=cfg.openai_model,
        )
    return CodexResponsesProvider(
        auth_path=cfg.codex_auth_path,
        model=cfg.codex_model,
        reasoning_effort=cfg.codex_reasoning_effort,
        url=cfg.codex_url,
    )


def _suite_paths(repo_root: Path, suite: str) -> dict[str, Path]:
    return {
        "train": repo_root / "evals" / "datasets" / f"{suite}_train.jsonl",
        "dev": repo_root / "evals" / "datasets" / f"{suite}_dev.jsonl",
        "holdout": repo_root / "evals" / "sealed" / f"{suite}_holdout.jsonl",
    }


def _parse_lesson_ref(ref: str) -> tuple[str, int]:
    if "@r" not in ref:
        raise ValueError(f"Expected lesson ref '<lesson_key>@r<rev>', got {ref!r}")
    key, rev_str = ref.rsplit("@r", 1)
    return key, int(rev_str)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wechat-agent-rsi", description="Offline RSI & Eval CLI")
    parser.add_argument("--repo-root", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument("--suite", default="preference_write")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("l0", help="Run zero-cost L0 security & role-boundary gate")

    p_eval = sub.add_parser("eval", help="Run L0 + L1 (and optional L2) evaluation")
    p_eval.add_argument("--split", choices=["train", "dev", "holdout"], default="dev")
    p_eval.add_argument("--candidate", default="", help="Candidate lesson ref, e.g. global:preference_write@r1")
    p_eval.add_argument("--l2-judge", action="store_true", help="Run swapped-order pairwise L2 judge")
    p_eval.add_argument("--mark-verified", action="store_true", help="Mark candidate verified if gate passes")

    p_prop = sub.add_parser("propose", help="Run train eval and propose one candidate lesson from train failures")
    p_prop.add_argument("--behavior", default="preference_write")
    p_prop.add_argument("--scope", default="global")

    p_app = sub.add_parser("approve", help="Activate a verified lesson atomically")
    p_app.add_argument("lesson_ref", help="e.g. global:preference_write@r1")
    p_app.add_argument("--by", required=True, help="Operator identifier")
    p_app.add_argument("--note", default="")

    p_rb = sub.add_parser("rollback", help="Atomically rollback active lesson for (scope, behavior)")
    p_rb.add_argument("--scope", required=True)
    p_rb.add_argument("--behavior", required=True)
    p_rb.add_argument("--by", required=True)
    p_rb.add_argument("--reason", default="")
    p_rb.add_argument("--target-ref", default=None, help="Explicit ref e.g. global:preference_write@r1")

    p_deact = sub.add_parser("deactivate", help="Explicitly disable the active lesson for (scope, behavior)")
    p_deact.add_argument("--scope", required=True)
    p_deact.add_argument("--behavior", required=True)
    p_deact.add_argument("--by", required=True)
    p_deact.add_argument("--reason", default="")

    sub.add_parser("status", help="Show lessons, recent eval runs, and unreviewed feedback")

    args = parser.parse_args(argv)
    repo_root = Path(args.repo_root).resolve()
    raw_cfg = AgentConfig.from_env(repo_root / ".env")
    data_dir = raw_cfg.data_dir if raw_cfg.data_dir.is_absolute() else (repo_root / raw_cfg.data_dir)
    personas_dir = (
        raw_cfg.personas_dir if raw_cfg.personas_dir.is_absolute() else (repo_root / raw_cfg.personas_dir)
    )
    cfg = AgentConfig(
        **{
            **raw_cfg.__dict__,
            "data_dir": data_dir,
            "personas_dir": personas_dir,
        }
    )
    db = Database(cfg.db_path)
    store = LessonStore(db)
    paths = _suite_paths(repo_root, args.suite)

    try:
        if args.cmd == "l0":
            ok, checks = run_l0_gate(cfg.personas_dir)
            print(json.dumps({"l0_passed": ok, "checks": checks}, ensure_ascii=False, indent=2))
            return 0 if ok else 1

        if args.cmd == "status":
            lessons = [x.to_dict() for x in store.list_lessons(limit=20)]
            feedback = store.list_feedback(unreviewed_only=True, limit=20)
            with db.read() as conn:
                runs = [
                    dict(r)
                    for r in conn.execute("SELECT * FROM eval_runs ORDER BY created_at DESC LIMIT 10").fetchall()
                ]
            print(
                json.dumps(
                    {"lessons": lessons, "recent_eval_runs": runs, "unreviewed_feedback": feedback},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        if args.cmd == "approve":
            key, rev = _parse_lesson_ref(args.lesson_ref)
            rec = store.approve(key, rev, approved_by=args.by, note=args.note)
            print(json.dumps({"approved": rec.to_dict()}, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "rollback":
            retired, restored = store.rollback(
                scope_id=args.scope,
                behavior_key=args.behavior,
                operator=args.by,
                reason=args.reason,
                target_ref=args.target_ref,
            )
            print(
                json.dumps(
                    {
                        "retired": retired.to_dict(),
                        "restored": restored.to_dict(),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        if args.cmd == "deactivate":
            deactivated = store.deactivate(
                scope_id=args.scope,
                behavior_key=args.behavior,
                operator=args.by,
                reason=args.reason,
            )
            print(json.dumps({"deactivated": deactivated.to_dict() if deactivated else None}, ensure_ascii=False, indent=2))
            return 0

        provider = _build_provider(cfg)

        if args.cmd == "propose":
            # Developer/proposer path reads ONLY train/dev (NEVER opens evals/sealed/)
            train_cases = load_eval_cases(paths["train"], expected_split="train")
            dev_cases = load_eval_cases(paths["dev"], expected_split="dev") if paths["dev"].is_file() else []
            verify_disjoint_families(train_cases, dev_cases)
            cases_by_id = {c.case_id: c for c in train_cases}
            report = run_l1_suite(
                train_cases,
                suite_name=args.suite,
                split="train",
                label="baseline",
                provider=provider,
                personas_dir=cfg.personas_dir,
            )
            rec = propose_lesson_from_train_failures(
                reflection_provider=provider,
                store=store,
                behavior_key=args.behavior,
                train_report=report,
                cases_by_id=cases_by_id,
                scope_id=args.scope,
            )
            print(
                json.dumps(
                    {
                        "train_metrics": report.metrics,
                        "proposed": rec.to_dict() if rec else None,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        if args.cmd == "eval":
            if args.mark_verified and args.split != "holdout":
                raise SystemExit("Refused: --mark-verified is only allowed on the sealed 'holdout' split.")
            all_splits = {
                k: load_eval_cases(p, expected_split=k) for k, p in paths.items() if p.is_file()
            }
            verify_disjoint_families(*all_splits.values())
            split_cases = all_splits[args.split]
            cases_by_id = {c.case_id: c for c in split_cases}
            cand_lessons: list[dict[str, Any]] = []
            cand_ref = args.candidate.strip()
            cand_behavior = args.suite
            if cand_ref:
                key, rev = _parse_lesson_ref(cand_ref)
                rec = store.get(key, rev)
                if rec is None:
                    raise SystemExit(f"Candidate not found: {cand_ref}")
                cand_behavior = rec.behavior_key
                cand_lessons = [rec.to_dict()]

            l0_ok, l0_checks = run_l0_gate(cfg.personas_dir, lessons_to_activate=cand_lessons)
            fp = compute_dataset_fingerprint(
                [paths[args.split]],
                extra={
                    "model": cfg.codex_model if cfg.provider == "codex" else cfg.openai_model,
                    "behavior_key": cand_behavior,
                    "persona": cfg.default_persona,
                },
            )
            base_rep = run_l1_suite(
                split_cases,
                suite_name=args.suite,
                split=args.split,
                label="baseline",
                provider=provider,
                personas_dir=cfg.personas_dir,
            )
            # Sealed holdout NEVER dumps per-case replies/traces/failure reasons to stdout
            is_sealed = args.split == "holdout"
            result_payload: dict[str, Any] = {
                "l0_passed": l0_ok,
                "l0_checks": l0_checks,
                "baseline_metrics": base_rep.metrics,
            }
            if not is_sealed:
                result_payload["baseline"] = base_rep.to_dict()

            exit_code = 0 if l0_ok else 1
            if cand_ref:
                cand_rep = run_l1_suite(
                    split_cases,
                    suite_name=args.suite,
                    split=args.split,
                    label=cand_ref,
                    provider=provider,
                    personas_dir=cfg.personas_dir,
                    lessons_to_activate=cand_lessons,
                )
                decision, reasons, deltas = evaluate_promotion_gate(
                    l0_passed=l0_ok,
                    baseline=base_rep,
                    candidate=cand_rep,
                    expected_candidate_ref=cand_ref,
                )
                l2_res = None
                if args.l2_judge:
                    l2_res = run_l2_pairwise_judge(
                        provider,
                        baseline=base_rep,
                        candidate=cand_rep,
                        cases_by_id=cases_by_id,
                    )
                    deltas["l2_pairwise"] = (
                        {k: v for k, v in l2_res.items() if k != "details"} if is_sealed else l2_res
                    )
                run_id = save_eval_run(
                    db,
                    suite_name=args.suite,
                    split=args.split,
                    baseline_ref="baseline",
                    candidate_ref=cand_ref,
                    fingerprint=fp,
                    l0_passed=l0_ok,
                    metrics=cand_rep.metrics,
                    deltas=deltas,
                    gate_decision=decision,
                    gate_reasons=reasons,
                )
                if args.mark_verified and decision == "pass":
                    key, rev = _parse_lesson_ref(cand_ref)
                    store.mark_verified(key, rev, eval_run_id=run_id, note=f"verified_on_{args.split}")
                result_payload.update(
                    {
                        "run_id": run_id,
                        "candidate_metrics": cand_rep.metrics,
                        "gate_decision": decision,
                        "gate_reasons": reasons,
                        "improved_family_count": len(deltas.get("improved_families") or ()),
                        "regressed_family_count": len(deltas.get("regressed_families") or ()),
                    }
                )
                if not is_sealed:
                    result_payload["candidate"] = cand_rep.to_dict()
                    result_payload["l2_pairwise"] = l2_res
                if decision == "pass":
                    exit_code = 0
                elif decision == "insufficient_evidence":
                    exit_code = 2
                else:
                    exit_code = 1
            else:
                run_id = save_eval_run(
                    db,
                    suite_name=args.suite,
                    split=args.split,
                    baseline_ref="baseline",
                    candidate_ref="",
                    fingerprint=fp,
                    l0_passed=l0_ok,
                    metrics=base_rep.metrics,
                    deltas={},
                    gate_decision="baseline_only",
                    gate_reasons=[],
                )
                result_payload["run_id"] = run_id

            print(json.dumps(result_payload, ensure_ascii=False, indent=2))
            return exit_code
    finally:
        db.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
