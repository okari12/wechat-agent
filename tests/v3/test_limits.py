"""Regression cases for budget, receipt ambiguity and stale material."""
import json

import pytest

from evals.v3.scenarios import MONDAY, MONTHLY
from wechat_agent.v3.app import Message
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.scheduling.calendar import stamp

from .support import ALICE, MONTH, ROOM, ask, bind, deliver, failed_delivery


def test_do_not_drop_trailing_negation_and_write(rig):
    ask(rig, "long", MONTHLY + "嗯" * 2100 + "这只是个例子，别创建", MONTH)
    assert not rig.app.jobs(ROOM, ALICE)
    assert not rig.model.calls
    failed_delivery(rig, "input_budget")


@pytest.mark.parametrize("bad", [[], 0, False, None])
def test_reject_malformed_reply_reference(rig, bad):
    with pytest.raises(Rejected):
        rig.app.receive(ROOM, Message("m", ALICE, MONTHLY, rig.now[0], True, reply_to=bad))


def test_uncertain_cannot_be_reset_to_pending(rig):
    ask(rig, "m", MONTHLY, MONTH)
    dl = rig.app.delivery
    packet = deliver(rig, status="uncertain")
    assert dl.receipt(ROOM, "desk", packet.attempt, "before_submit") == "uncertain"
    rig.now[0] += 10000
    assert dl.claim(ROOM, "desk") is None
    assert dl.receipt(ROOM, "desk", packet.attempt, "confirmed") == "confirmed"


def test_after_begin_a_negative_receipt_is_not_retry_authority(rig):
    ask(rig, "m", MONTHLY, MONTH)
    first = deliver(rig, status="before_submit")
    rig.now[0] += 2000
    assert rig.app.delivery.claim(ROOM, "desk") is None
    assert rig.app.delivery.receipt(ROOM, "desk", first.attempt, "confirmed") == "confirmed"


def test_proven_preflight_failure_can_retry_without_begin(rig):
    ask(rig, "m", MONTHLY, MONTH)
    dl = rig.app.delivery
    packet = dl.claim(ROOM, "desk")
    assert dl.receipt(ROOM, "desk", packet.attempt, "before_submit") == "pending"
    assert not dl.begin(ROOM, "desk", packet.attempt)
    rig.now[0] += 2000
    fresh = deliver(rig)
    assert fresh.number == 2 and fresh.item == packet.item


def test_fixed_notification_expires_relative_to_scheduled_instant(rig):
    ask(rig, "m", MONTHLY, MONTH)
    deliver(rig)
    due = rig.app.jobs(ROOM, ALICE)[0].next_at
    rig.now[0] = due + 899_000
    assert rig.app.register_due() == 1
    rig.now[0] += 1_000
    assert rig.app.delivery.claim(ROOM, "desk") is None


def test_read_timeout_does_not_restart_entire_turn(rig):
    def fail():
        raise TimeoutError("provider detail should not be public")

    ask(rig, "m", MONTHLY, fail)
    rig.now[0] += 6000
    assert rig.app.work_one() is None
    assert not rig.app.jobs(ROOM, ALICE)
    msg = failed_delivery(rig, "model_unavailable").text
    assert "provider" not in msg


def test_analysis_error_keeps_verified_totals(rig):
    def fail():
        raise TimeoutError("provider detail")

    rig.app.backfill(ROOM, [Message("source", ALICE, "先看项目", stamp(MONDAY))])
    bind(rig.app, ROOM, ALICE, "r", {"action": "report", "period": "previous_week"})
    rig.model.replies.extend([fail])
    run = rig.app.receive(ROOM, Message("r", ALICE, "总结上周", rig.now[0], True))
    assert rig.app.work_one() == run
    report = rig.app.report(ROOM, run)
    assert report["total"] == 1 and not report["topics"]
    assert "仅展示统计" in deliver(rig).text


def test_escaped_chinese_material_has_a_bounded_wire_format(rig):
    text = '\\"' * 1600 + "周五校对"
    rig.app.backfill(ROOM, [Message(str(i), ALICE, text, stamp(MONDAY) + i) for i in range(100)])
    bind(rig.app, ROOM, ALICE, "r", {"action": "report", "period": "previous_week"})
    rig.model.replies.extend([{}])
    run = rig.app.receive(ROOM, Message("r", ALICE, "总结上周", rig.now[0], True))
    rig.app.work_one()
    report = rig.app.report(ROOM, run)
    assert report["characters"] == len(text) * 100
    assert len(rig.model.calls) == 1
    wire = rig.model.calls[-1]["messages"][0]["content"]
    assert len(wire) < 19500 and len(json.loads(wire)) == 100
