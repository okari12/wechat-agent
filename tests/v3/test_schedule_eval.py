from .support import Model, service_inputs


def test_schedule_evaluation_checks_real_plan_and_outbox_without_returning_material(monkeypatch):
    from evals.v3.schedules import evaluate

    model = Model()
    from evals.v3 import schedules

    from .native_support import tools

    services = {
        "month": {
            "action": "create",
            "trigger": {"kind": "monthly", "day": 4},
            "period": "previous_month",
            "format": "image",
        },
        "threshold": {
            "action": "create",
            "trigger": {"kind": "condition", "messages_gt": 500},
            "period": "today",
        },
        "event": {"action": "create", "trigger": {"kind": "event", "topic": "招聘信息"}},
        "unresolved": {
            "action": "create",
            "trigger": {"kind": "weekly", "weekday": 5, "hour": 21},
            "period": "this_week",
            "focus": "unresolved",
        },
    }
    service_inputs(monkeypatch, schedules, lambda app, scope, message: services.get(scope.peer))
    model.replies = [
        tools(
            (
                "once",
                "schedule",
                {"action": "create", "trigger": {"kind": "at", "after_minutes": 30}, "text": "交材料"},
            )
        ),
        "好",
        tools(
            (
                "every",
                "schedule",
                {"action": "create", "trigger": {"kind": "every", "minutes": 120}, "text": "喝水"},
            )
        ),
        "好",
        {"matches": [2]},
        {"issues": [{"source": 2, "evidence": 2, "status": "open"}]},
        "这只是一个例子。",
    ]
    result = evaluate(model)
    assert result["passed"] == len(result["checks"]) == 9
    assert result["calls"] == 7 and "交材料" not in str(result) and "海报" not in str(result)
