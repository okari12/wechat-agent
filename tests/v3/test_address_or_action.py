"""Calling someone by name, calling them to do something, and withdrawing a request."""

import pytest

from wechat_agent.v3.app import Message, Scope

from .native_support import receive, run, tools
from .support import ALICE, ROOM, deliver
from .test_grounded_memory import book as book  # noqa: PLC0414
from .test_grounded_memory import save

ANCHOR = 1798000000000
CLOCK = {"kind": "at", "local": "2026-12-24 09:00"}


@pytest.mark.parametrize(
    "body",
    [
        "以后叫我喝水",
        "以后叫我每天喝水",
        "下次叫我喝杯水",
        "以后叫我吃点药",
        "以后叫我九点喝水",
        "以后叫我吃药",
        "从现在起叫我睡觉",
        "下次叫我出门",
        "下次叫我提个醒",
        "以后叫我早点睡",
        "下次叫我上课",
        "以后叫我起身",
        "下次叫我醒醒",
        "以后别叫我睡觉了",
    ],
)
def test_activity_cannot_replace_or_retract_address(book, body):
    save(book, "address", "以后叫我小蓝")
    book.model.calls.clear()
    book.model.replies = ["再确认一下时间。"]
    run(book, body, "new")
    assert "已设置" not in deliver(book).text and not book.web.calls
    assert [note["text"] for note in book.app.memories(ROOM, ALICE)] == ["小蓝"]
    assert not book.app.jobs(ROOM, ALICE)


@pytest.mark.parametrize(
    "body", ["每天叫我发哥", "明早九点叫我发发", "每天喊我小周", "每天叫我睡美人"]
)
def test_address_is_not_a_schedule(book, body):
    book.model.replies = ["你希望我以后这样称呼你吗？"]
    run(book, body)
    assert not book.app.jobs(ROOM, ALICE)
    assert "称呼" in deliver(book).text


@pytest.mark.parametrize(
    "body,subject",
    [
        ("明早九点叫醒我，先别叫了", "，先别叫了"),
        ("明早九点给我提个醒开会，先撤销吧", "开会，先撤销吧"),
        ("介绍一下月球，另外明早九点叫醒我，算了吧", "，算了吧"),
        ("明早九点叫醒我，明天十点叫醒我", "，明天十点叫醒我"),
        ("明早九点提醒我开会，明天十点给我提个醒喝水", "开会，明天十点给我提个醒喝水"),
        ("明早九点叫我喝水，撤回", "喝水，撤回"),
        ("明早九点给我提个醒：去开会，算了取消", "去开会，算了取消"),
    ],
)
def test_withdrawn_or_multiple_requests_cannot_create_single_job(book, body, subject):
    proposal = {"action": "create", "trigger": CLOCK, "text": subject}
    book.model.replies = [tools(("write", "schedule", proposal)), "月球是地球的卫星。"]
    run(book, body)
    assert not book.app.jobs(ROOM, ALICE)
    assert "已设置" not in deliver(book).text and not book.web.calls


@pytest.mark.parametrize(
    "body,subject",
    [
        ("明早九点叫醒我", "叫醒我"),
        ("明早九点提醒我取消酒店", "取消酒店"),
        ("明早九点提醒我撤回申请", "撤回申请"),
        ("明早九点给我提个醒：去开会", "去开会"),
        ("明早九点叫我喝水", "喝水"),
        ("介绍一下月球，另外明早九点叫醒我", "叫醒我"),
        ("明早九点喊我一下去开会", "去开会"),
        ("明早九点叫我发月报", "发月报"),
    ],
)
def test_personal_reminder_preserves_subject_and_address(book, body, subject):
    save(book, "address", "从现在起叫我小马")
    book.model.replies = [
        tools(
            (
                "write",
                "schedule",
                {
                    "action": "create",
                    "trigger": CLOCK,
                    "text": subject,
                    **({"evidence": "明早九点叫醒我"} if "另外" in body else {}),
                },
            )
        ),
        "月球是地球的卫星。",
    ]
    run(book, body, "new")
    assert [job.text for job in book.app.jobs(ROOM, ALICE)] == [subject]
    assert [note["text"] for note in book.app.memories(ROOM, ALICE)] == ["小马"]
    assert "已设置" in deliver(book).text


@pytest.mark.parametrize(
    "body,stop",
    [
        ("明早九点叫醒我", "别叫醒我了"),
        ("明早九点叫醒我", "算了吧"),
        ("明早九点叫我喝水", "别叫我喝水了"),
        ("明早九点提醒我开会", "别提醒了"),
        ("明天上午9点给我提个醒：去开会", "不用提醒我去开会了"),
        ("介绍一下月球，另外明早九点叫醒我", "先别叫了"),
    ],
)
def test_withdraw_only_pending_order_before_model(book, body, stop):
    book.app.merge_ms = 1000
    first = receive(book, body)
    book.now[0] += 300
    child = receive(book, stop, "withdraw")
    assert first != child
    assert book.app.status(ROOM, ALICE, first)["state"] == "cancelled"
    assert "停止" in deliver(book).text
    book.now[0] += 5000
    assert (
        not book.app.work_one()
        and not book.model.calls
        and not book.app.jobs(ROOM, ALICE)
    )


@pytest.mark.parametrize(
    "stop,actor,quote",
    [
        ("别叫我小蓝了", ALICE, ""),
        ("别叫我吃药了", ALICE, ""),
        ("别叫醒我了", ALICE, ""),
        ("解释一下别提醒了", ALICE, ""),
        ("别提醒了？", ALICE, ""),
        ("别提醒了", "bob", ""),
        ("别叫我喝水了", ALICE, "other"),
        ("先别叫了", "bob", "request"),
    ],
)
def test_name_unrelated_subject_or_other_actor_cannot_withdraw(
    book, stop, actor, quote
):
    book.app.merge_ms = 1000
    first = receive(book, "明早九点叫我喝水")
    book.now[0] += 300
    book.app.receive(
        ROOM, Message("later", actor, stop, book.now[0], True, reply_to=quote)
    )
    assert book.app.status(ROOM, ALICE, first)["state"] == "queued"


@pytest.mark.parametrize("second", ["明早九点提醒我开会", "介绍一下月球"])
def test_short_stop_does_not_choose_between_pending_requests(book, second):
    book.app.merge_ms = 1000
    first = receive(book, "明早九点叫醒我")
    book.now[0] += 100
    other = receive(book, second, "other")
    book.now[0] += 100
    receive(book, "算了吧", "stop")
    assert all(
        book.app.status(ROOM, ALICE, r)["state"] == "queued" for r in (first, other)
    )


def test_stop_after_commit_cannot_remove_existing_job(book):
    book.model.replies = [
        tools(
            (
                "write",
                "schedule",
                {"action": "create", "trigger": CLOCK, "text": "叫醒我"},
            )
        ),
        "好的",
    ]
    rid = run(book, "明早九点叫醒我")
    receive(book, "别叫醒我了", "stop")
    assert book.app.status(ROOM, ALICE, rid)["state"] == "committed"
    assert [j.text for j in book.app.jobs(ROOM, ALICE)] == ["叫醒我"]


def test_withdrawal_during_model_call_invalidates_the_pending_write(book):
    def choose():
        book.now[0] += 100
        receive(book, "别叫我喝水了", "stop")
        return tools(
            (
                "write",
                "schedule",
                {"action": "create", "trigger": CLOCK, "text": "喝水"},
            )
        )

    book.model.replies = [choose, "好的"]
    rid = run(book, "明早九点叫我喝水")
    assert book.app.status(ROOM, ALICE, rid)["state"] == "cancelled"
    assert not book.app.jobs(ROOM, ALICE)
    assert "停止" in deliver(book).text


def test_withdrawal_in_a_different_group_does_not_cross_scope(book):
    other = Scope(ROOM.account, "group", "other")
    book.app.configure(other, enabled=True)
    rid = receive(book, "明早九点叫醒我")
    book.app.receive(other, Message("stop", ALICE, "别叫醒我了", book.now[0], True))
    assert book.app.status(ROOM, ALICE, rid)["state"] == "queued"


def test_address_even_if_same_as_reminder_subject_cannot_withdraw(book):
    rid = receive(book, "明早九点提醒我小蓝")
    receive(book, "别叫我小蓝了", "stop")
    assert book.app.status(ROOM, ALICE, rid)["state"] == "queued"
