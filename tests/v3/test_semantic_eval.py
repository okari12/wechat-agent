"""Validate the scorer on a fixed port before any optional real-model run."""
import json

from evals.v3.replay import Script
from evals.v3.semantic import evaluate

from .support import MONTH, WEEK


def test_scorer_counts_effects_and_wrong_action_even_when_provider_returns_json():
    class Model(Script):
        def chat(self, **kwargs):
            data = json.loads(kwargs["messages"][0]["content"])
            if isinstance(data, dict) and "turns" in data:
                self.responses.append({"text": "这是一个请求别人提醒的句子。"})
            elif isinstance(data, list):
                self.responses.append({"topics": [{"title": "说明", "body": "补说明", "kind": "todo", "refs": [2]}]})
            else:
                action = {
                    "下月先跳一次": "skip",
                    "改成五号吧": "edit",
                    "取消发月报那条": "cancel",
                }.get(data["request"])
                if action:
                    decision = {"action": action, "ref": data["jobs"][0]["ref"]}
                    if action == "edit":
                        decision["changes"] = {"day": 5}
                else:
                    decision = {
                        "每个月4号提醒发月报": MONTH,
                        "每周五晚上九点发本群周报长图": WEEK,
                        "帮我回顾上周，结尾单列待办": {"action": "report", "period": "previous_week", "focus": "tasks"},
                        "先不要创建每个月4号提醒发月报的日程": MONTH,  # intentionally wrong
                    }.get(data["request"], {"action": "answer"})
                self.responses.append(decision)
            return super().chat(**kwargs)

    result = evaluate(Model())
    assert [key for key, good in result["checks"].items() if not good] == ["negative_no_create"]
    assert result["calls"] >= len(result["checks"])
    assert result["passed"] == len(result["checks"]) - 1
    assert "发月报" not in json.dumps(result, ensure_ascii=False)


def test_missing_provider_cannot_pass_negative_cases():
    result = evaluate(Script())
    assert result["passed"] == 0
