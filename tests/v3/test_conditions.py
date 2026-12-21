"""Business dates, exact live counts, isolation, recovery and revalidation."""
import pytest

from wechat_agent.v3.contracts import Message, Rejected, Scope
from wechat_agent.v3.scheduling.calendar import DAY, window

from .support import ALICE, ANALYSIS, ROOM, ask, deliver

WATCH = {"history.read", "schedule.watch"}
CONDITION = {"action": "create", "trigger": {"kind": "condition", "messages_gt": 500}, "period": "today"}
TEXT = {"action": "create", "trigger": {"kind": "condition", "messages_gt": 2}, "text": "休息一下"}


def messages(rig, first, end, *, scope=ROOM):
    for i in range(first, end + 1):
        m = Message(str(i), "member", f"校对 {i}", rig.now[0])
        assert rig.app.receive(scope, m) is None


def test_501st_live_message_is_included_and_only_one_run_per_local_day(rig):
    app = rig.app
    app.grant(ROOM, ALICE, WATCH | {"schedule.report"})
    ask(rig, "sub", "每天消息超过500条就总结一次", CONDITION)
    assert "500" in deliver(rig).text
    job, = app.jobs(ROOM, ALICE)
    assert app.preview(ROOM, ALICE, {"action": "pause", "ref": job.ref})["next_at"] is None
    app.backfill(ROOM, [Message("old", "m", "补录", rig.now[0])])
    for msg in (Message("bot", "account", "自己的消息", rig.now[0]),
                Message("own", "sys", "报告", rig.now[0], kind="bot"),
                Message("late", "m", "过期", rig.now[0] - 600_000),
                Message("admin", "m", "变更", rig.now[0], kind="system")):
        assert app.receive(ROOM, msg) is None
    messages(rig, 1, 499)
    assert not app.work_one() and not app.register_due()
    messages(rig, 500, 500)
    assert not app.work_one() and not rig.model.calls
    rig.app = rig.reopen()
    messages(rig, 501, 501)
    messages(rig, 501, 502)
    rig.model.replies.append(ANALYSIS)
    run = rig.app.work_one()
    assert run and not rig.app.work_one()
    assert rig.app.report(ROOM, run)["total"] == 501
    assert "501" in deliver(rig).text
    rig.app.exclude(ROOM, "1")
    rig.app.exclude(ROOM, "2")
    messages(rig, 503, 504)
    assert not rig.app.work_one() and len(rig.model.calls) == 1
    rig.now[0] = window("today", rig.now[0])[0] + DAY
    messages(rig, 505, 1004)
    assert not rig.app.work_one()
    messages(rig, 1005, 1005)
    rig.model.replies.append(ANALYSIS)
    run = rig.app.work_one()
    assert rig.app.report(ROOM, run)["total"] == 501
    assert "501" in deliver(rig).text and not rig.app.work_one()


def test_fixed_threshold_uses_today_before_subscription_and_excludes_other_rooms(rig):
    app = rig.app
    other = Scope("account", "group", "other")
    app.configure(other, enabled=True)
    messages(rig, 1, 1)
    messages(rig, 2, 20, scope=other)
    app.grant(ROOM, ALICE, WATCH)
    app.manage(ROOM, ALICE, "create", TEXT)
    messages(rig, 2, 2)
    app.exclude(ROOM, "1")
    messages(rig, 3, 3)
    assert not app.delivery.claim(ROOM, "desk")
    messages(rig, 4, 4)
    assert "休息一下" in deliver(rig).text and not rig.model.calls
    assert not app.delivery.claim(other, "desk")
    assert not app.work_one() and not app.register_due()


def test_condition_revocation_and_retroactive_activation_do_not_replay(rig):
    app = rig.app
    with pytest.raises(Rejected, match="watch_forbidden"):
        app.manage(ROOM, ALICE, "a", TEXT)
    app.grant(ROOM, ALICE, WATCH)
    messages(rig, 1, 4)
    app.manage(ROOM, ALICE, "a", TEXT)
    messages(rig, 5, 5)
    assert not app.delivery.claim(ROOM, "desk")
    rig.now[0] += DAY
    messages(rig, 6, 8)
    row = app.delivery.claim(ROOM, "desk")
    assert row
    app.grant(ROOM, ALICE, {"history.read", "schedule.repeat"})
    assert not app.delivery.begin(ROOM, "desk", row.attempt)
    job, = app.jobs(ROOM, ALICE)
    assert job.state == "paused"
    app.grant(ROOM, ALICE, WATCH)
    app.manage(ROOM, ALICE, "r", {"action": "resume", "ref": job.ref})
    messages(rig, 9, 10)
    assert not app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize("trigger", [
    {"kind": "condition", "messages_gt": True},
    {"kind": "condition", "messages_gt": 0},
    {"kind": "condition", "messages_gt": 10, "code": "untrusted"},
    {"kind": "condition", "messages_gt": 1, "at_ms": 123},
])
def test_conditions_are_registered_program_checks_only(rig, trigger):
    rig.app.grant(ROOM, ALICE, WATCH)
    with pytest.raises(Rejected):
        rig.app.manage(ROOM, ALICE, "invalid", dict(TEXT, trigger=trigger))
    assert not rig.app.jobs(ROOM, ALICE)


def test_today_only_does_not_turn_into_an_indefinite_watch_or_reactivate_tomorrow(rig):
    app = rig.app
    app.grant(ROOM, ALICE, WATCH)
    only = dict(TEXT, trigger={**TEXT["trigger"], "today_only": True})
    assert "仅今天" in app.manage(ROOM, ALICE, "once", only)
    messages(rig, 1, 3)
    assert "休息一下" in deliver(rig).text
    assert not app.jobs(ROOM, ALICE)
    other = dict(only, trigger={**only["trigger"], "messages_gt": 10})
    app.manage(ROOM, ALICE, "later", other)
    rig.now[0] += DAY
    app.register_due()
    assert not app.jobs(ROOM, ALICE)
    messages(rig, 11, 24)
    assert not app.delivery.claim(ROOM, "desk")
