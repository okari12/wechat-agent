"""Validate the scorer on a fixed port before any optional real-model run."""

import json

from evals.v3.replay import Script
from evals.v3.semantic import evaluate

from .native_support import tools
from .support import MONTH, WEEK, Model, service_inputs


def test_scorer_counts_effects_and_wrong_action_even_when_provider_returns_json(monkeypatch):
    from evals.v3 import semantic

    def selected(app, scope, msg):
        if msg.key in ("edit", "skip", "cancel"):
            (job,) = app.jobs(scope, msg.actor)
            return {
                "action": msg.key,
                "ref": job.ref,
                **({"changes": {"day": 5}} if msg.key == "edit" else {}),
            }
        if msg.key == "report":
            return {"action": "report", "period": "previous_week", "focus": "tasks"}

    service_inputs(monkeypatch, semantic, selected)
    # Check both non-authoritative responses independently; the quoted request must still succeed.
    for invalid in (tools(("wrong", "schedule", MONTH)), json.dumps(MONTH)):
        model = Model()
        model.replies = [
            tools(("month", "schedule", MONTH)),
            "好",
            tools(("week", "schedule", WEEK)),
            "好",
            {"topics": [{"title": "说明", "body": "补说明", "kind": "todo", "refs": [2]}]},
            invalid,
            *([] if isinstance(invalid, str) else ["已设置提醒。"]),
            "这句话的意思是希望有人提醒发月报。",
        ]
        result = evaluate(model)
        assert [key for key, good in result["checks"].items() if not good] == ["negative_no_create"]
        assert not model.replies
        assert result["calls"] == len(model.calls) == (7 if isinstance(invalid, str) else 8)
        assert result["passed"] == len(result["checks"]) - 1
        assert "发月报" not in json.dumps(result, ensure_ascii=False)


def test_missing_provider_cannot_pass_negative_cases():
    result = evaluate(Script())
    assert result["passed"] == 0
