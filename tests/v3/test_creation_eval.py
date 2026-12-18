from .support import Model, ANALYSIS


def test_voice_chart_and_report_share_one_planner_and_preserve_source_boundaries():
    from evals.v3.creation import evaluate
    provider = Model()
    provider.replies = [
        {"action": "chart", "kind": "line", "title": "净增人数", "unit": "人",
         "points": [["周一", -12], ["周二", 0], ["周三", 43]]},
        {"action": "chart", "kind": "bar", "unit": "%", "points": [["东区", 27.1], ["西区", 72.9]]},
        {"action": "report", "period": "today"}, ANALYSIS, {"action": "render"},
        {"action": "speak"}, {"text": "下午好。"}, {"action": "transcribe"},
        {"action": "answer"}, {"text": "温水浇灌。"},
    ]
    result = evaluate(provider)
    assert result["passed"] == len(result["checks"]) == 8, result
    assert result["calls"] == 10 and "温水" not in str(result) and "净增" not in str(result)
