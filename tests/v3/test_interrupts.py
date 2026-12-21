"""In-process arrivals are classified at checkpoints, before publishing any stale effect."""
import json
from dataclasses import replace

from wechat_agent.v3.contracts import Message
from wechat_agent.v3.reporting import cloud

from .native_support import tools
from .support import ALICE, ANALYSIS, MONTH, ROOM, bind, deliver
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

    bind(rig.app, ROOM, ALICE, "incoming-a", dict(REPORT, period="this_week"))
    rig.model.replies = [interrupted, {"relation": "amend"}]
    assert rig.app.work_one() == parent
    revision = rig.app.status(ROOM, ALICE, parent)
    assert revision["revision"] == 2 and revision["state"] == "queued" and revision["model_calls"] == 2
    assert not rig.app.report(ROOM, parent) and not rig.app.delivery.claim(ROOM, "desk")
    amend, child, unrelated = arrivals
    assert say(rig, "b", "只看上周") == amend
    assert rig.app.status(ROOM, ALICE, amend)["reason"] == "amendment"
    assert rig.app.status(ROOM, "intruder", unrelated)["parent"] is None
    rig.app = rig.reopen()
    bind(rig.app, ROOM, ALICE, "incoming-b", REPORT)
    bind(rig.app, ROOM, ALICE, "incoming-c", CLOUD)
    rig.model.replies = [{"relation": "after"}, ANALYSIS, "请说明时间。"]
    assert rig.app.work_one() == parent
    assert rig.app.report(ROOM, parent)["total"] == 2
    prompt = json.loads(rig.model.calls[2]["messages"][0]["content"])
    assert "只看上周" in str(prompt) and "改成昨天" not in str(prompt)
    assert rig.app.work_one() == child
    assert rig.app.status(ROOM, ALICE, child)["reason"] == "waiting_report"
    deliver(rig)
    assert rig.app.work_one() == child
    text = deliver(rig).text
    assert "poster" in text and "outdated" not in text
    assert rig.app.work_one() == unrelated
    assert rig.app.status(ROOM, ALICE, parent)["model_calls"] == 4


def with_actions(rig):
    rig.app.native_read = replace(rig.app.native_read, actions=True)
    rig.app.grant(ROOM, ALICE, {"history.read", "schedule.repeat"})
    return rig


def test_cancel_at_planner_checkpoint_cannot_commit_a_reminder(trial):
    rig = with_actions(trial)
    parent = say(rig, "a", "每个月4号提醒发月报")

    def changed_mind():
        nonlocal child
        child = say(rig, "b", "算了，刚才这件事先别做了")
        return tools(("propose", "schedule", MONTH))

    child = None
    rig.model.replies = [changed_mind, json.dumps({"relation": "cancel"})]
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
        return "可以记住偏好。"

    bind(rig.app, ROOM, ALICE, "incoming-b", MONTH)
    rig.model.replies = [new_task, {"relation": "independent"}]
    assert rig.app.work_one() == parent
    assert "记住" in deliver(rig).text
    assert rig.app.work_one() == other[0]
    assert "已设置" in deliver(rig).text
    assert len(rig.app.jobs(ROOM, ALICE)) == 1


def test_invalid_interruption_decision_never_commits_a_write(trial):
    rig = with_actions(trial)
    parent = say(rig, "a", "每月4号提醒发月报")

    def changed_mind():
        say(rig, "b", "先别这样")
        return tools(("propose", "schedule", MONTH))

    rig.model.replies = [changed_mind, json.dumps({"relation": "amend", "parent": "other"})]
    assert rig.app.work_one() == parent
    assert rig.app.status(ROOM, ALICE, parent)["state"] == "cancelled"
    assert not rig.app.jobs(ROOM, ALICE)
    assert "确认" in deliver(rig).text and not rig.app.work_one()


def test_explicit_other_quote_is_not_consumed_as_an_amendment(rig):
    parent = say(rig, "a", "看看你能做什么")
    def new_request():
        say(rig, "b", "看看它", reply="other")
        return "可以记住偏好。"

    rig.model.replies = [new_request]
    assert rig.app.work_one() == parent
    assert rig.app.status(ROOM, ALICE, parent)["reason"] == "answer" and len(rig.model.calls) == 1
