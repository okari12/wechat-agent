"""A task result and an ordinary reminder cannot stand in for each other's authority."""

import pytest

from wechat_agent.v3.app import Message, Scope
from wechat_agent.v3.delivery import outbox as delivery
from wechat_agent.v3.persistence import runtime

from .native_support import run, tools
from .support import ALICE, MONTH, ROOM, deliver
from .test_job_handoff import create_reminder, tick
from .test_job_handoff import trial_with_jobs as trial_with_jobs  # noqa: PLC0414
from .test_job_tasks import change, current, request


def control(action="cancel", target="这项定时委托", **fields):
    return tools(
        ("control", "schedule", {"action": action, "target": target, **fields})
    )


def commit_test_result(t):
    """Simulate the completion receipt to test which task a follow-up may affect."""
    with t.app.store.write() as db:
        run = runtime.claim_run(db, t.now[0])
        assert run["job"] and not run["event"]
        delivery.enqueue(db, ROOM.key, run["id"], t.now[0], "模拟委托结果")
        runtime.finish_run(db, run, "committed", "answer", t.now[0])


@pytest.fixture
def executed(trial_with_jobs):
    t = trial_with_jobs
    change(t, **request(t))
    tick(t)
    commit_test_result(t)
    return t


@pytest.mark.parametrize(
    "text,action",
    [
        ("取消刚才那个任务", "cancel"),
        ("帮我取消这个任务吧", "cancel"),
        ("暂停这项定时委托", "pause"),
    ],
)
def test_status_reply_preserves_its_exact_task_target(executed, text, action):
    t = executed
    deliver(t)
    from .test_diagnostics import status_view
    assert "定时委托" in str(status_view(t, "刚才你做了什么？", "status"))
    t.model.replies = [control(action), "收到"]
    rid = run(t, text, key="control")
    assert t.app.status(ROOM, ALICE, rid)["reason"] == action
    assert [job.state for job in t.app.jobs(ROOM, ALICE)] == (
        ["paused"] if action == "pause" else []
    )
    assert not t.web.calls


@pytest.mark.parametrize(
    "case", ["other_chat", "other_actor", "interruption", "unconfirmed", "late"]
)
def test_deictic_cancel_never_borrows_another_receipt(executed, case):
    t = executed
    packet = None if case in ("unconfirmed", "late") else deliver(t)
    if case == "interruption":
        t.app.receive(ROOM, Message("aside", "bob", "刚才说的是什么？", t.now[0]))
    scope = ROOM
    if case == "other_chat":
        scope = Scope("account", "group", "elsewhere")
        t.app.configure(scope, enabled=True)
    actor = "bob" if case == "other_actor" else ALICE
    quote = packet.item if case in ("other_chat", "other_actor") else ""
    t.model.replies = [control(), "收到"]
    rid = t.app.receive(
        scope,
        Message("control", actor, "取消刚才那个任务", t.now[0], True, reply_to=quote),
    )
    if case == "late":
        deliver(t)
    assert rid and t.app.work_one() == rid
    assert current(t).state == "active"


@pytest.mark.parametrize("fixed", [False, True])
def test_explicit_reminder_only_selects_a_fixed_job(trial_with_jobs, fixed):
    t = trial_with_jobs
    args = request(t)
    args["task"].update(objective="查天气")
    change(t, **args)
    if fixed:
        change(t, **dict(MONTH, text="查天气"))
    t.model.replies = [control(target="查天气"), "收到"]
    run(t, "取消查天气的提醒")
    assert current(t).format == "agent"


def test_explicit_delegation_never_cancels_a_fixed_receipt(trial_with_jobs):
    t = trial_with_jobs
    create_reminder(t, MONTH, "每月4号提醒我发月报")
    t.model.replies = [control(target="这条提醒"), "收到"]
    run(t, "取消这项定时委托", key="control")
    assert current(t).format == "text"


def test_timer_delivery_prevents_edit_of_earlier_unrelated_receipt(trial_with_jobs):
    t = trial_with_jobs
    change(t, **request(t))
    job = current(t)
    t.now[0] = job.next_at - 15000
    t.model.replies = [tools(("create", "schedule", MONTH)), "好"]
    run(t, "每月4号提醒我发月报", key="other")
    assert "发月报" in deliver(t).text
    t.now[0] = job.next_at
    assert t.app.register_due() == 1
    commit_test_result(t)
    deliver(t)
    t.model.replies = [control("edit", "这条提醒", changes={"day": 5}), "收到"]
    run(t, "改五号吧", key="move")
    assert [j.rule["day"] for j in t.app.jobs(ROOM, ALICE) if j.format == "text"] == [4]
