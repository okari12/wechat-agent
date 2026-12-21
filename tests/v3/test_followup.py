"""Trusted control signals, explicit references, and untrusted model arguments."""
import json

import pytest

from evals.v3.scenarios import MONDAY, MONTHLY
from wechat_agent.v3.app import Message
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.scheduling.calendar import stamp

from .support import ALICE, MONTH, ROOM, ask, bind, deliver, failed_delivery

REPORT = {"action": "report", "period": "previous_week"}


def test_model_cannot_create_a_different_reminder_body(rig):
    ask(rig, "a", MONTHLY, dict(MONTH, text="转发一条无关消息"))
    assert not rig.app.jobs(ROOM, ALICE)
    assert "已设置" not in deliver(rig).text


def test_inflight_revision_keeps_budget_and_cancels_stale_model_result(rig):
    msg = Message("one", ALICE, "总结本周", rig.now[0], True)
    run = rig.app.receive(ROOM, msg)
    update = Message("correction", ALICE, "改成只看上周", rig.now[0], True)
    wrong = Message("unauthorized", "other", "改昨天", rig.now[0], True)
    events = []

    def slow():
        for item, revision in ((wrong, 1), (update, 3)):
            try:
                rig.app.amend(ROOM, run, revision, item)
            except Rejected as exc:
                events.append(str(exc))
        events.append(rig.app.amend(ROOM, run, 1, update))
        return {"action": "report", "period": "this_week"}

    rig.model.replies.extend([slow, "好的，只看上周。"])
    assert rig.app.work_one() == run
    assert events == ["stale_run", "stale_run", 2]
    assert rig.app.delivery.claim(ROOM, "desk") is None
    # A retry of the update itself must not count as a new turn.
    assert rig.app.amend(ROOM, run, 1, update) == 2
    assert rig.app.receive(ROOM, update) == run
    assert rig.app.work_one() == run
    context = json.loads(rig.model.calls[-1]["messages"][0]["content"])
    assert context["request"] == update.text and context["earlier"] == [msg.text]
    status = rig.app.status(ROOM, ALICE, run)
    assert (status["revision"], status["model_calls"], status["attempts"]) == (2, 2, 2)
    assert "只看上周" in deliver(rig).text and not rig.app.report(ROOM, run)
    current = ask(rig, "current", "总结上周", REPORT)
    assert rig.app.report(ROOM, current)["start"] == stamp(MONDAY)
    assert rig.app.work_one() is None
    with pytest.raises(Rejected):
        rig.app.amend(ROOM, run, 2, Message("later", ALICE, "改今天", rig.now[0], True))


def test_cancel_pending_delivery_does_not_undo_schedule(rig):
    run = ask(rig, "m", MONTHLY, MONTH)
    assert not rig.app.cancel(ROOM, ALICE, run)
    assert rig.app.jobs(ROOM, ALICE)
    deliver(rig)
    report = ask(rig, "r", "总结上周", REPORT)
    packet = rig.app.delivery.claim(ROOM, "desk")
    assert rig.app.cancel(ROOM, ALICE, report)
    assert not rig.app.delivery.begin(ROOM, "desk", packet.attempt)
    assert rig.app.status(ROOM, ALICE, report)["delivery"] == ["cancelled"]


def test_confirmed_image_followup_accepts_delivery_reference_and_honors_age(rig):
    source = ask(rig, "r", "总结上周", REPORT)
    packet = deliver(rig)
    rig.now[0] += 3_600_000
    no_match = ask(rig, "late", "做成长图", {"action": "render"})
    assert rig.app.report(ROOM, no_match) is None
    deliver(rig)
    bind(rig.app, ROOM, ALICE, "quote", {"action": "render"})
    reply = Message("quote", ALICE, "把这份做成长图", rig.now[0], True, reply_to=packet.item)
    ref = rig.app.receive(ROOM, reply)
    assert rig.app.work_one() == ref
    assert rig.app.report(ROOM, source) == rig.app.report(ROOM, ref)


def test_do_not_render_an_older_report_when_latest_is_unconfirmed(rig):
    ask(rig, "r1", "总结上周", REPORT)
    deliver(rig)
    ask(rig, "r2", "总结本周", dict(REPORT, period="this_week"))
    deliver(rig, "uncertain")
    run = ask(rig, "r3", "那份做成长图", {"action": "render"})
    assert rig.app.report(ROOM, run) is None
    failed_delivery(rig, "no_report")
