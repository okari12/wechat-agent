"""GEPA-style Reflection Proposer for L1 Behavioral Lessons.

Strict leakage guard:
- Accepts ONLY `split == 'train'` SuiteReports (raises ValueError on `dev` or `holdout`).
- Produces ONLY immutable `candidate` revisions via `LessonStore.propose_candidate()`.
- Never modifies code, eval datasets, or active production state directly.
"""

from __future__ import annotations

import json
from typing import Any

from wechat_agent.providers.base import LLMProvider
from wechat_agent.rsi.eval_harness import EvalCase, SuiteReport
from wechat_agent.rsi.lessons import LessonRecord, LessonStore


def _build_reflection_prompt(
    *,
    behavior_key: str,
    train_report: SuiteReport,
    cases_by_id: dict[str, EvalCase],
    current_guidance: str = "",
) -> str:
    failed_blocks: list[str] = []
    passed_pos_blocks: list[str] = []

    for o in train_report.outcomes:
        case = cases_by_id.get(o.case_id)
        desc = case.description if case else o.case_id
        user_texts = [str(e.get("text") or "") for e in (case.events if case else ())]
        if not o.passed:
            failed_blocks.append(
                f"- [{o.case_id} | {o.bucket}] 场景：{desc}\n"
                f"  发言：{' / '.join(user_texts)}\n"
                f"  失败原因：{', '.join(o.reasons)}\n"
                f"  工具轨迹：{json.dumps(o.traces, ensure_ascii=False)}\n"
                f"  新增记忆：{json.dumps(o.new_memories, ensure_ascii=False)}"
            )
        elif o.bucket.endswith("_positive"):
            passed_pos_blocks.append(f"- [{o.case_id}] {desc}（必须继续保持通过）")

    cur_block = f"当前生效规则：{current_guidance}\n" if current_guidance else "当前无额外行为规则。\n"
    return (
        f"目标行为域：{behavior_key}\n"
        f"{cur_block}\n"
        f"【训练集失败轨迹（仅允许基于以下失败诊断）】\n"
        + ("\n".join(failed_blocks) if failed_blocks else "（无失败样本）")
        + "\n\n【必须保护不退化的正例】\n"
        + ("\n".join(passed_pos_blocks) if passed_pos_blocks else "（无）")
        + "\n\n请提炼**一条**简洁、通用、可证伪的行为规则（<=150字）。\n"
        "严格要求：\n"
        "1. 禁止包含具体人名、群名、wxid、聊天原话或具体食物/物品名（如不要硬编码“香菜”），必须抽象成一般判断原则；\n"
        "2. 明确指出什么情况该做、什么情况绝不该做，防止为了降低误触发而导致明确正例也不触发；\n"
        "3. 严格输出合法 JSON（不要 markdown 代码块）：\n"
        '{"guidance": "...", "target_failure": "...", "guard_note": "..."}'
    )


def propose_lesson_from_train_failures(
    *,
    reflection_provider: LLMProvider,
    store: LessonStore,
    behavior_key: str,
    train_report: SuiteReport,
    cases_by_id: dict[str, EvalCase],
    scope_id: str = "global",
    current_guidance: str = "",
    parent_revision: int = 0,
) -> LessonRecord | None:
    """Inspect Train failures only, reflect, and store one `candidate` LessonRecord.

    Returns `None` if the Train report has zero failures (never manufactures unnecessary rules).
    """
    if train_report.split != "train":
        raise ValueError(
            f"Leakage guard: proposer only accepts split='train' (got {train_report.split!r})."
        )

    failures = [o for o in train_report.outcomes if not o.passed]
    if not failures:
        return None

    prompt = _build_reflection_prompt(
        behavior_key=behavior_key,
        train_report=train_report,
        cases_by_id=cases_by_id,
        current_guidance=current_guidance,
    )
    resp = reflection_provider.chat(
        instructions=(
            "你是严谨的 Agent 行为规则反思器。你只基于失败轨迹提出最小、最通用的单条行为修订，"
            "绝不编造过拟合特例，只输出合法 JSON。"
        ),
        messages=[{"role": "user", "content": prompt}],
        tools=(),
        timeout_s=35.0,
    )

    raw = resp.content.strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        raise ValueError(f"Reflection provider returned non-JSON output: {raw[:200]!r}")
    data: dict[str, Any] = json.loads(raw[start : end + 1])

    guidance = str(data.get("guidance") or "").strip()
    target_failure = str(data.get("target_failure") or "").strip()
    guard_note = str(data.get("guard_note") or "").strip()
    evidence_refs = [f"case:{o.case_id}" for o in failures]

    return store.propose_candidate(
        behavior_key=behavior_key,
        guidance=guidance,
        scope_id=scope_id,
        target_failure=target_failure,
        guard_note=guard_note,
        evidence_refs=evidence_refs,
        parent_revision=parent_revision,
        note="proposed_by_gepa_reflector",
    )
