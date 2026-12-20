"""Score applied effects, cross-group isolation and the absence of silent side effects."""

import json
from types import SimpleNamespace

from evals.v3.memory import evaluate


def apply_services(monkeypatch):
    """Test the memory service and the ordinary offline prompt separately from model routing."""
    from evals.v3 import memory

    from .support import service_inputs

    def operations(app, scope, msg):
        if msg.key in ("event-2", "event-6"):
            (fact,) = app.memories(scope, msg.actor)
            if msg.key == "event-6":
                return {"action": "forget", "ref": fact["ref"]}
            return {"action": "remember", "ref": fact["ref"], "text": "先讲原因再给结论"}
        return {
            "event-0": {"action": "remember", "text": "我喜欢先看结论"},
            "event-3": {"action": "memories"},
            "event-5": {"action": "reset"},
        }.get(msg.key)

    monkeypatch.setattr(memory, "profile", lambda _: None)
    service_inputs(monkeypatch, memory, operations)


class Model:
    def chat(self, **kwargs):
        return SimpleNamespace(content="示例回答")


def test_effects_of_real_turns_define_success(monkeypatch):
    apply_services(monkeypatch)
    result = evaluate(Model())
    assert all(result["checks"].values()) and result["calls"] == 4, result
    assert "结论" not in json.dumps(result, ensure_ascii=False)


def test_failed_provider_cannot_pass_memory_evaluation():
    assert not any(evaluate(None)["checks"].values())


def test_single_call_response_must_also_exclude_forgotten_and_other_group_facts(monkeypatch):
    apply_services(monkeypatch)

    class Short(Model):
        def chat(self, **kw):
            data = json.loads(kw["messages"][0]["content"])
            if data["request"] in ("你好，今天聊点什么", "推荐一个今天的话题"):
                assert "结论" not in str(kw["messages"])
            return SimpleNamespace(content="聊周末吧。")

    result = evaluate(Short())
    assert all(result["checks"].values()) and result["calls"] == 4, result
