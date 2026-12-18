"""In-process arrivals are classified at checkpoints, before publishing any stale effect."""
import json

from wechat_agent.v3 import cloud
from wechat_agent.v3.contracts import Message
from .support import ALICE, ANALYSIS, MONTH, ROOM, deliver
from .test_report_dependencies import CLOUD, REPORT, populate


def say(rig, key, value, actor=ALICE, reply=""):
    return rig.app.receive(ROOM, Message("incoming-" + key, actor, value, rig.now[0], True, reply_to=reply))


def test_a01_revision_suppresses_stale_summary_and_followup_uses_only_confirmed_result(rig, monkeypatch):
    monkeypatch.setattr(cloud, "FONTS", ())
    populate(rig)
    rig.app.backfill(ROOM, [Message("wrong", "bob", "outdated", rig.now[0]-100)])
    parent = say(rig, "a", "总结一下本周")
    arrivals = []

    def interrupted():
        arrivals.append(say(rig, "b", "只看上周"))
        arrivals.append(say(rig, "c", "这份做完，再画张词云"))
        arrivals.append(say(rig, "d", "改成昨天", actor="intruder"))
        return ANALYSIS

    rig.model.replies = [dict(REPORT, period="this_week"), interrupted, {"relation": "amend"}]
    assert rig.app.work_one() == parent
    revision = rig.app.status(ROOM, ALICE, parent)
    assert revision["revision"] == 2 and revision["state"] == "queued" and revision["model_calls"] == 3
    assert not rig.app.report(ROOM, parent) and not rig.app.delivery.claim(ROOM, "desk")
    amend, child, unrelated = arrivals
    assert say(rig, "b", "只看上周") == amend
    assert rig.app.status(ROOM, ALICE, amend)["reason"] == "amendment"
    assert rig.app.status(ROOM, "intruder", unrelated)["parent"] is None
    rig.app = rig.reopen()
    rig.model.replies = [REPORT, {"relation": "after"}, ANALYSIS, CLOUD, {"action": "clarify"}]
    assert rig.app.work_one() == parent
    assert rig.app.report(ROOM, parent)["total"] == 2
    prompt = json.loads(rig.model.calls[3]["messages"][0]["content"])
    assert prompt["request"] == "只看上周" and "改成昨天" not in str(prompt)
    assert rig.app.work_one() == child
    assert rig.app.status(ROOM, ALICE, child)["reason"] == "waiting_report"
    deliver(rig)
    assert rig.app.work_one() == child
    text = deliver(rig).text
    assert "poster" in text and "outdated" not in text
    assert rig.app.work_one() == unrelated
    assert rig.app.status(ROOM, ALICE, parent)["model_calls"] == 6


def test_cancel_at_planner_checkpoint_cannot_commit_a_reminder(rig):
    parent = say(rig, "a", "每个月4号提醒发月报")
    def changed_mind():
        nonlocal child
        child = say(rig, "b", "算了，刚才这件事先别做了")
        return MONTH
    child = None
    rig.model.replies = [changed_mind, {"relation": "cancel"}]
    assert rig.app.work_one() == parent
    assert not rig.app.jobs(ROOM, ALICE)
    assert rig.app.status(ROOM, ALICE, parent)["state"] == "cancelled"
    assert rig.app.status(ROOM, ALICE, child)["parent"] == parent
    assert "已停止" in deliver(rig).text
    assert not rig.app.work_one() and not rig.app.delivery.claim(ROOM, "desk")


def test_independent_arrival_not_absorbed_and_model_cannot_choose_other_run(rig):
    parent = say(rig, "a", "帮忙")
    other = []
    def new_task():
        other.append(say(rig, "b", "每月4号提醒发月报"))
        return {"action": "help"}
    rig.model.replies = [new_task, {"relation": "independent"}, MONTH]
    assert rig.app.work_one() == parent
    assert "记住" in deliver(rig).text
    assert rig.app.work_one() == other[0]
    assert "已设置" in deliver(rig).text
    assert len(rig.app.jobs(ROOM, ALICE)) == 1


def test_invalid_interruption_decision_never_commits_a_write(rig):
    parent = say(rig, "a", "每月4号提醒发月报")
    def changed_mind():
        say(rig, "b", "先别这样")
        return MONTH
    rig.model.replies = [changed_mind, {"relation": "amend", "parent": "other"}]
    assert rig.app.work_one() == parent
    assert rig.app.status(ROOM, ALICE, parent)["state"] == "cancelled"
    assert not rig.app.jobs(ROOM, ALICE)
    assert "确认" in deliver(rig).text and not rig.app.work_one()


def test_explicit_other_quote_is_not_consumed_as_an_amendment(rig):
    parent = say(rig, "a", "看看你能做什么")
    def new_request():
        say(rig, "b", "看看它", reply="other")
        return {"action": "help"}
    rig.model.replies = [new_request]
    assert rig.app.work_one() == parent
    assert rig.app.status(ROOM, ALICE, parent)["reason"] == "help" and len(rig.model.calls) == 1
