import json

import pytest

from evals.v3.scenarios import MONDAY
from wechat_agent.v3.contracts import Message
from wechat_agent.v3.reporting import cloud
from wechat_agent.v3.scheduling.calendar import stamp

from .support import ALICE, ANALYSIS, ROOM, ask, bind, deliver, failed_delivery

REPORT = {"action": "report", "period": "previous_week"}
CLOUD = {"action": "wordcloud", "source": "report"}


def populate(rig):
    rig.app.backfill(ROOM, [Message("a", "bob", "poster poster", stamp(MONDAY)),
                            Message("b", ALICE, "meeting poster", stamp(MONDAY)+1000)])


def begin(rig, cmd=None):
    bind(rig.app, ROOM, ALICE, "q", cmd or REPORT)
    rig.model.replies = [ANALYSIS]
    run = rig.app.receive(ROOM, Message("q", ALICE, "总结上周", rig.now[0], True))
    assert rig.app.work_one() == run
    return run


def text_only(monkeypatch):
    monkeypatch.setattr(cloud, "FONTS", ())


@pytest.mark.parametrize("action", [CLOUD, {"action": "render"}])
def test_followup_waits_for_confirmation_and_reuses_parent_snapshot_across_restart(rig, action, monkeypatch):
    text_only(monkeypatch)
    populate(rig)
    parent = begin(rig)
    rig.app.backfill(ROOM, [Message("late", "bob", "unseen unseen", stamp(MONDAY)+500)])
    child = ask(rig, "child", "刚才那份再画一张", action)
    assert child != parent
    assert rig.app.status(ROOM, ALICE, child)["reason"] == "waiting_report"
    assert rig.app.work_one() is None
    rig.app = rig.reopen()
    deliver(rig)
    assert rig.app.work_one() == child
    status = rig.app.status(ROOM, ALICE, child)
    assert status["attempts"] == 1 and status["model_calls"] == 0
    assert status["parent"] == parent and len(rig.model.calls) == 1
    packet = deliver(rig)
    if action == CLOUD:
        assert "poster  3" in packet.text and "unseen" not in packet.text and "2 条" in packet.text
    else:
        assert rig.app.report(ROOM, parent) == rig.app.report(ROOM, child)


def test_recent_report_preserves_exact_limit_even_when_times_tie(rig, monkeypatch):
    text_only(monkeypatch)
    rig.app.backfill(ROOM, [Message(str(i), "bob", word, stamp(MONDAY)) for i, word in enumerate(
        ("excluded", "excluded", "included", "included", "included"))])
    begin(rig, {"action": "report", "period": "recent", "count": 3})
    deliver(rig)
    rig.app.backfill(ROOM, [Message("late", "bob", "excluded", stamp(MONDAY))])
    ask(rig, "cloud", "刚才那份做词云", CLOUD)
    text = deliver(rig).text
    assert "included  3" in text and "excluded" not in text


@pytest.mark.parametrize("resolution", ["uncertain", "cancelled", "timeout"])
def test_failed_parent_never_uses_an_older_report_or_a_default_window(rig, resolution, monkeypatch):
    text_only(monkeypatch)
    populate(rig)
    ask(rig, "prior", "今天的日报", {"action": "report", "period": "today"})
    deliver(rig)
    parent = begin(rig)
    source = rig.app.delivery.claim(ROOM, "desk")
    child = ask(rig, "child", "再来词云", CLOUD)
    if resolution == "uncertain":
        assert rig.app.delivery.begin(ROOM, "desk", source.attempt)
        rig.app.delivery.receipt(ROOM, "desk", source.attempt, "uncertain")
    elif resolution == "cancelled":
        assert rig.app.cancel(ROOM, ALICE, parent)
    else:
        rig.now[0] += 61_000
    assert rig.app.work_one() == child
    assert rig.app.status(ROOM, ALICE, child)["reason"] == "no_report"
    if resolution == "timeout":
        rig.app.cancel(ROOM, ALICE, parent)
    failed_delivery(rig, "no_report")


def test_another_member_cannot_take_report_by_event_id_and_no_raw_injection(rig):
    rig.app.grant(ROOM, "bob", {"history.read"})
    populate(rig)
    parent = begin(rig)
    packet = deliver(rig)
    bind(rig.app, ROOM, "bob", "other", CLOUD)
    rid = rig.app.receive(ROOM, Message("other", "bob", "按这张画", rig.now[0], True, reply_to=packet.item))
    rig.app.work_one()
    assert rig.app.status(ROOM, "bob", rid)["reason"] == "no_report"
    deliver(rig)
    ask(rig, "injection", "再做一张", dict(CLOUD, parent=parent, period="today"))
    assert "2 条" not in deliver(rig).text
    assert parent not in json.dumps(rig.model.calls, ensure_ascii=False)
