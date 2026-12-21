import json
from dataclasses import FrozenInstanceError
from threading import Event

import pytest

from wechat_agent.v3.app import Application
from wechat_agent.v3.host.hooks import ContextHooks, Hint, Hook

from .support import ALICE, ROOM, ask, deliver

REPORT = {"action": "report", "period": "previous_week"}


def test_only_known_material_can_be_selected_in_priority_order():
    views = []

    def select(view):
        views.append(view)
        with pytest.raises(FrozenInstanceError):
            view.query = "change user"
        return ("b",)

    hooks = ContextHooks((
        Hook("second", lambda view: ("a", "b"), priority=5),
        Hook("first", select, priority=1),
        Hook("forge", lambda view: ("external",)),
        Hook("oversize", lambda view: ("c",), max_bytes=8),
    ))
    hints = (Hint("a", "one"), Hint("b", "two"), Hint("c", "size bound"))
    result = hooks.enrich("query", hints)
    assert result.selected == (hints[1], hints[0])
    assert result.issues == (("forge", "invalid"), ("oversize", "oversize"))
    assert views[0].sources == hints
    with pytest.raises(ValueError):
        ContextHooks((Hook("same", select), Hook("same", select)))


def test_late_projection_is_ignored_and_busy_slot_is_bounded():
    entered, release = Event(), Event()

    def slow(view):
        entered.set()
        release.wait(3)
        return ("a",)

    hooks = ContextHooks((Hook("slow", slow, max_ms=20),))
    try:
        first = hooks.enrich("query", (Hint("a", "material"),))
        assert entered.wait(1)
        assert first.issues == (("slow", "timeout"),) and not first.selected
        next_result = hooks.enrich("query", (Hint("a", "material"),))
        assert next_result.issues == (("slow", "busy"),) and not next_result.selected
    finally:
        release.set()


def test_first_party_projection_is_bound_to_actor_and_has_no_raw_message(rig):
    ask(rig, "r", "总结上周", REPORT)
    deliver(rig)
    rig.app.grant(ROOM, "other", {"history.read"})
    ask(rig, "no", "上次报告是什么？", "请再说下是哪份。", actor="other")
    deliver(rig)
    other = json.loads(rig.model.calls[-1]["messages"][0]["content"])
    assert not other.get("hints")
    ask(rig, "yes", "上次报告是什么？", "是上周的。")
    own = json.loads(rig.model.calls[-1]["messages"][0]["content"])
    assert "2026-12-07" in own["hints"]["last_report"]
    assert ALICE not in str(own["hints"]) and "总结上周" not in str(own["hints"])


def test_hook_failure_cannot_mutate_permissions_or_change_outcome(rig):
    ask(rig, "r", "总结上周", REPORT)
    deliver(rig)

    def revoke(view):
        rig.app.grant(ROOM, ALICE, set())

    rig.app.close()
    rig.app = Application(rig.apps[0].store.root, provider=rig.model, merge_ms=0, clock=lambda: rig.now[0],
                          context_hooks=(Hook("revoke", revoke),))
    rig.apps.append(rig.app)
    result = ask(rig, "lookup", "上次报告是什么？", "没有其他信息。")
    deliver(rig)
    report = ask(rig, "r2", "再做一次", REPORT)
    assert rig.app.report(ROOM, report) is not None
    trace = rig.app.status(ROOM, ALICE, result)["trace"]
    assert any(e["stage"] == "context.enrich" and e["code"] == "revoke.error" for e in trace)
