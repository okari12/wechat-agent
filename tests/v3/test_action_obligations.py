"""A missing action must survive time parsing, repair, wrong-channel answers and delivery."""

from dataclasses import replace
from datetime import datetime

import pytest

from wechat_agent.v3.calendar import CN, display, stamp

from .native_support import names, run, tools
from .support import ALICE, MONTH, ROOM, ask, deliver

PROMISE = "好嘞，交给我，到点我喊你。"
ORDER = "明早九点提醒我开会"
LOCAL = "2027-01-01 09:00"
SINGLE = {"action": "create", "text": "开会", "trigger": {"kind": "at", "local": LOCAL}}


@pytest.fixture
def service(trial):
    trial.app.native_read = replace(trial.app.native_read, actions=True)
    trial.now[0] = stamp(datetime(2026, 12, 31, 23, 58, tzinfo=CN))
    return trial


@pytest.mark.parametrize("prompt", [ORDER, "明早九点喊我开会", "明天09:00提醒我开会"])
def test_no_commit_no_promise_even_if_wording_evades_receipt_filters(service, prompt):
    r = service
    r.model.replies = [PROMISE, "九点准时见，包在我身上！"]
    rid = run(r, prompt)
    assert not r.app.jobs(ROOM, ALICE)
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "reminder_not_created"
    assert len(r.model.calls) == 2 and all("schedule" in names(c) for c in r.model.calls)
    assert "没有创建" in deliver(r).text


def test_local_time_is_supplied_by_host_and_rechecked_when_committing(service):
    r = service
    r.model.replies = [PROMISE, tools(("write", "schedule", SINGLE)), "已经在所有群里设好了"]
    rid = run(r, ORDER)
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "create"
    typ = next(t["function"] for t in r.model.calls[0]["tools"] if t["function"]["name"] == "schedule")
    assert "local" in typ["parameters"]["properties"]["trigger"]["properties"]
    (job,) = r.app.jobs(ROOM, ALICE)
    assert display(job.next_at) == LOCAL
    out = deliver(r).text
    assert "所有群" not in out and "开会" in out and LOCAL in out


@pytest.mark.parametrize(
    "trigger",
    [
        {"kind": "at", "local": "2027-01-01 10:00"},
        {"kind": "at", "local": LOCAL, "after_minutes": 10},
        {"kind": "at", "after_minutes": 542},
        {"kind": "monthly", "day": 1},
    ],
)
def test_local_authority_cannot_be_replaced_with_another_trigger(service, trigger):
    r = service
    r.model.replies = [tools(("write", "schedule", dict(SINGLE, trigger=trigger))), PROMISE]
    run(r, ORDER)
    assert not r.app.jobs(ROOM, ALICE) and PROMISE not in deliver(r).text


@pytest.mark.parametrize("prompt,ask_for", [("明天提醒我开会", "几点"), ("明早九点提醒我", "什么")])
def test_missing_field_is_a_targeted_question_without_a_paid_retry(service, prompt, ask_for):
    r = service
    r.model.replies = [tools(("ask", "schedule", {"op": "create"})), PROMISE]
    run(r, prompt)
    assert ask_for in deliver(r).text
    assert len(r.model.calls) == 2 and not r.app.jobs(ROOM, ALICE)


def test_paraphrase_of_a_personal_reminder_is_not_a_public_subscription(service):
    r = service
    r.app.grant(ROOM, ALICE, {"schedule.repeat"})
    r.model.replies = [tools(("write", "schedule", MONTH)), "已安排"]
    run(r, "每个月4号记得叫我发月报")
    (job,) = r.app.jobs(ROOM, ALICE)
    assert job.text == "发月报" and not job.period


@pytest.mark.parametrize("action", ["answer", "speak"])
def test_old_decision_route_cannot_bypass_required_action_with_an_answer(rig, action):
    ask(rig, "promise", ORDER, {"action": action, "text": PROMISE})
    assert PROMISE not in deliver(rig).text
    assert not rig.app.jobs(ROOM, ALICE)
