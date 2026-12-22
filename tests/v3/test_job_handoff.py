"""Checks at the clock boundary, with no task executor installed."""

from dataclasses import replace
from datetime import datetime

import pytest

from wechat_agent.v3.scheduling import calendar

from .native_support import receive, result, run, tools
from .support import ALICE, ROOM, deliver
from .test_job_tasks import CAPS, change, current, request


@pytest.fixture
def trial_with_jobs(trial):
    trial.now[0] = calendar.stamp(datetime(2026, 12, 20, 16, 30, tzinfo=calendar.CN))
    trial.app.native_read = replace(trial.app.native_read, actions=True)
    trial.app.grant(ROOM, ALICE, CAPS)
    return trial


def create_reminder(t, plan, question):
    def before_stop():
        assert not t.app.jobs(ROOM, ALICE)
        assert not t.app.delivery.claim(ROOM, "desk")
        assert result(t.model.calls[-1], "order")["proposal"] == "pending_commit"
        return "模型的承诺不能当回执。"

    t.model.replies = [tools(("order", "schedule", plan)), before_stop]
    rid = run(t, question)
    receipt = deliver(t)
    assert "已设置" in receipt.text and "承诺" not in receipt.text
    assert not t.web.calls
    assert receive(t, question) == rid and t.app.work_one() is None
    return current(t)


def tick(t):
    profile = t.app.native_read
    job = current(t)
    t.now[0] = job.next_at - 1
    assert t.app.register_due() == 0
    t.now[0] += 1
    t.app.close()
    t.app = t.reopen(profile)
    assert t.app.register_due() == 1
    t.app.close()
    t.app = t.reopen(profile)
    assert not t.app.register_due()


def test_fixed_notification_never_executes_its_text_or_uses_a_model_when_due(
    trial_with_jobs,
):
    t = trial_with_jobs
    plan = {
        "action": "create",
        "trigger": {"kind": "weekly", "weekday": 1, "hour": 9, "minute": 0},
        "text": "查上周 AI 新闻",
    }
    job = create_reminder(t, plan, "每周一早上九点提醒我查上周 AI 新闻")
    assert job.format == "text"
    tick(t)
    assert "查上周 AI 新闻" in deliver(t).text
    assert len(t.model.calls) == 2 and not t.app.work_one() and not t.web.calls


def test_connection_mismatch_fails_closed_and_does_not_run_a_legacy_planner(
    trial_with_jobs,
):
    t = trial_with_jobs
    change(t, **request(t))
    tick(t)
    t.app.native_read = replace(t.app.native_read, model="changed")
    rid = t.app.work_one()
    assert t.app.status(ROOM, ALICE, rid)["reason"] == "job_connection_changed"
    assert current(t).state == "paused"
    assert not t.model.calls and not t.web.calls
    assert "连接" in deliver(t).text
    assert not t.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize(
    "text",
    [
        "每天9点查天气，先不设",
        "每天9点查天气我自己来",
        "每天9点查天气的任务暂停一下",
        "每天9点查天气的任务改到10点",
        "每天九点查天气，算了",
        "每天9点查天气，先问我",
        "每天9点查天气是假如我这么说",
        "每天9点查天气，我确认后再执行",
        "每天9点查天气转给别人",
        "帮忙转述每天9点查天气",
        "每天9点查天气？",
        "每天9点查天气，晚上八点再查一次",
        "每周五查群里谁工作能力最差",
        "每周五查其他群的排期发到本群",
    ],
)
def test_no_create_for_unclear_retracted_or_existing_plans(trial_with_jobs, text):
    t = trial_with_jobs
    t.model.replies = [tools(("order", "schedule", request(t))), "好了"]
    run(t, text)
    assert not t.app.jobs(ROOM, ALICE) and not t.web.calls
