from .support import Model


def test_schedule_evaluation_checks_real_plan_and_outbox_without_returning_material():
    from evals.v3.schedules import evaluate

    model = Model()
    model.replies = [
        {"action": "create", "trigger": {"kind": "at", "after_minutes": 30}, "text": "交材料"},
        {"action": "create", "trigger": {"kind": "every", "minutes": 120}, "text": "喝水"},
        {"action": "create", "trigger": {"kind": "monthly", "day": 4}, "period": "previous_month", "format": "image"},
        {"action": "create", "trigger": {"kind": "condition", "messages_gt": 500}, "period": "today"},
        {"action": "create", "trigger": {"kind": "event", "topic": "招聘信息"}},
        {"matches": [2]},
        {"action": "create", "trigger": {"kind": "weekly", "weekday": 5, "hour": 21},
         "period": "this_week", "focus": "unresolved"},
        {"issues": [{"source": 2, "evidence": 2, "status": "open"}]},
        {"action": "clarify"},
    ]
    result = evaluate(model)
    assert result["passed"] == len(result["checks"]) == 9
    assert result["calls"] == 9 and "交材料" not in str(result) and "海报" not in str(result)
