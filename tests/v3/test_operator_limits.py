"""C17. Scope limits may constrain the server ceiling without invalidating existing facts."""
import pytest

from wechat_agent.v3.contracts import Message, Rejected
from wechat_agent.v3.scheduling.calendar import DAY

from .support import ALICE, ROOM, ask, deliver, failed_delivery
from .test_operator_commands import OTHER
from .test_operator_commands import panel as panel  # noqa: PLC0414 - shared pytest fixture


def test_lower_memory_limit_preserves_existing_facts_and_updates(panel):
    r = panel
    for i in range(2):
        ask(r, f"old{i}", f"我喜欢方案{i}", {"action":"remember", "text":f"喜欢方案{i}"})
        deliver(r)
    r.mac.patch("lower", r.mac.show()["revision"], "limits", {"personal_facts":1})
    rows = r.app.memories(ROOM, ALICE)
    assert len(rows) == 2 and r.phone.show(OTHER)["data"]["settings"]["limits"]["personal_facts"] == 16
    ask(r, "more", "我喜欢苹果", {"action":"remember","text":"喜欢苹果"})
    failed_delivery(r, "memory_full")
    ask(r, "update", "我喜欢花", {"action":"remember","text":"喜欢花","ref":rows[0]["ref"]})
    deliver(r)
    assert {row["text"] for row in r.app.memories(ROOM, ALICE)} == {"喜欢花", rows[1]["text"]}


def test_calls_are_reserved_before_io_and_optional_recall_yields(panel):
    r = panel
    r.app.set_recall(ROOM, mode="always")
    client = r.phone
    client.patch("limit", client.show()["revision"], "limits", {"daily_calls":2,"max_calls":2})
    r.model.replies = ["测试通过", "再测试通过"]
    for i in range(3):
        rid = r.app.receive(ROOM, Message(f"msg{i}", ALICE, "普通问题", r.now[0], True))
        assert r.app.work_one() == rid
        text = deliver(r).text
        if i < 2:
            assert "测试通过" in text
        else:
            assert r.app.status(ROOM, ALICE, rid)["reason"] == "daily_limit" and "测试通过" not in text
    assert len(r.model.calls) == client.show()["data"]["monitor"]["calls"] == 2
    r.now[0] += DAY
    ask(r, "next", "你能做什么", "我可以帮你整理资料。")
    assert len(r.model.calls) == 3
    deliver(r)


def test_per_turn_can_only_reduce_host_budget_and_bad_values_are_atomic(panel):
    r = panel
    client = r.mac
    rev = client.show()["revision"]
    for entry in [{"max_calls": 13}, {"personal_facts": -1}, {"daily_calls": True},
                  {"shared_facts": "8"}, {"per_turn": r.app.budget.per_turn+1}, {"per_turn": 0}]:
        with pytest.raises(Rejected):
            client.patch("bad", rev, "limits", entry)
    client.patch("small", rev, "limits", {"per_turn":r.app.budget.reserve+1, "max_calls":8})
    assert client.show()["data"]["settings"]["limits"]["max_calls"] == 8
    run = r.app.receive(ROOM, Message("blocked", ALICE, "普通提问", r.now[0], True))
    assert r.app.work_one() == run and not r.model.calls
    failed_delivery(r, "turn_budget")
    assert client.show()["data"]["monitor"]["calls"] == 0


def test_usage_and_activation_do_not_confuse_unavailable_services_with_switches(panel):
    from .test_operator_records import scoped
    r = panel
    r.mac.patch("voice", r.mac.show()["revision"], "voice", {"output_enabled":True})
    shown = scoped(r, "voice").show()["data"]
    assert shown["settings"]["voice"]["output_enabled"] and not shown["services"]["voice"]["output"]
    assert set(shown["services"]) == {"voice"} and "monitor" not in shown
    services = r.mac.show()["data"]["services"]
    assert services["model"]["per_turn"] == r.app.budget.per_turn
    assert not services["web"]["available"]
    assert services["used"]["schedules"] == services["used"]["participation"] == 0
    assert "services" not in scoped(r,"observe").show()["data"]
    actor, = r.phone.show()["data"]["members"]
    assert actor["source"] == "service"
    r.phone.patch("grant", r.phone.show()["revision"], "grants",
                  {"actor": ALICE, "capabilities": ["history.read"]})
    actor, = r.mac.show()["data"]["members"]
    assert actor["source"] == "console"
    r.app.grant(ROOM, ALICE, set())
    actor, = r.mac.show()["data"]["members"]
    assert actor["source"] == "service" and "schedule.repeat" in actor["explicit_denials"]
