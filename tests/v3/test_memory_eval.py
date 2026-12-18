"""Score applied effects, cross-group isolation and the absence of silent side effects."""
import json
from types import SimpleNamespace

from evals.v3.memory import evaluate


class Model:
    def __init__(self):
        self.sequence = iter(["remember", "answer", "open_skill", "edit", "memories",
                              "answer", "reset", "open_skill", "forget", "answer", "answer"])

    def chat(self, *, messages, **kwargs):
        data = json.loads(messages[0]["content"])
        if "turns" in data:
            value = {"text": "示例回答"}
        else:
            action = next(self.sequence)
            value = {"action": action}
            if action == "remember":
                value["text"] = "我喜欢先看结论"
            elif action == "open_skill":
                value["name"] = "memory"
            elif action in ("edit", "forget"):
                value["ref"] = data["material"]["memory"][0]["ref"]
                if action == "edit":
                    value.update(action="remember", text="先讲原因再给结论")
        return SimpleNamespace(content=json.dumps(value))


def test_effects_of_real_turns_define_success():
    result = evaluate(Model())
    assert all(result["checks"].values()) and result["calls"] >= 11
    assert "结论" not in json.dumps(result, ensure_ascii=False)


def test_failed_provider_cannot_pass_memory_evaluation():
    assert not any(evaluate(None)["checks"].values())


def test_single_call_response_must_also_exclude_forgotten_and_other_group_facts():
    class Short(Model):
        def chat(self, **kw):
            answer = super().chat(**kw)
            data = json.loads(kw["messages"][0]["content"])
            if data.get("answer_style") and json.loads(answer.content).get("action") == "answer":
                return SimpleNamespace(content='{"action":"answer","text":"聊周末吧。"}')
            return answer

    result = evaluate(Short())
    assert all(result["checks"].values()), result
