"""A clarification is scoped to the previously delivered question and to the same requester."""

from dataclasses import replace
from datetime import datetime

import pytest

from wechat_agent.v3.contracts import Message
from wechat_agent.v3.scheduling.calendar import CN, display, stamp

from .native_support import last_tool, names, readonly_followup, receive, run, tools
from .support import ALICE, MONTH, ROOM, deliver
from .test_operator_commands import OTHER

LOCAL = "2026-12-21 09:00"
ORDER = {"action": "create", "trigger": {"kind": "at", "local": LOCAL}, "text": "开会"}
WRITE = tools(("apply", "schedule", ORDER))


@pytest.fixture
def calendar(trial):
    r = trial
    r.now[0] = stamp(datetime(2026, 12, 20, 23, 58, tzinfo=CN))
    r.app.native_read = replace(r.app.native_read, actions=True)
    r.app.grant(ROOM, ALICE, {"schedule.repeat"})
    return r


def question(r, first="明天提醒我开会", receipt="confirmed"):
    r.model.replies = [tools(("ask", "schedule", {"op": "create"})), "请补充。"]
    rid = run(r, first, key="first")
    assert r.app.status(ROOM, ALICE, rid)["reason"] in ("reminder_missing_time", "reminder_missing_text")
    assert r.model.calls and not r.app.jobs(ROOM, ALICE)
    r.model.calls.clear()
    return deliver(r, receipt)


@pytest.mark.parametrize(
    "first,answer,quoted",
    [
        ("明天提醒我开会", "上午九点", False),
        ("提醒我明天开会", "上午九点", False),
        ("提醒我明天九点", "提醒我开会", False),
        ("提醒我上午九点开会", "明天", False),
        ("明天提醒我开会", "明早九点", False),
        ("上午九点提醒我开会", "明天", False),
        ("明天 提醒我 开会", "09:00", False),
        ("明天提醒我开会", "9点", True),
        ("提醒我开会", "明早九点", False),
        ("明早九点提醒我", "提醒我开会", False),
        ("明早九点提醒我", "开会", True),
    ],
)
def test_complete_one_slot_then_require_model_proposal_and_actual_commit(calendar, first, answer, quoted):
    r = calendar
    receipt = question(r, first)
    r.now[0] += 1000
    r.model.replies = [WRITE, "已设好"]
    rid = run(r, answer, reply_to=receipt.item if quoted else "")
    assert "schedule" in names(r.model.calls[0])
    assert "schedule_question" in str(r.model.calls[0]["messages"])
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "create"
    assert LOCAL in deliver(r).text
    [job] = r.app.jobs(ROOM, ALICE)
    assert (job.text, display(job.next_at)) == ("开会", LOCAL)


def test_prior_date_survives_midnight_and_restart(calendar):
    r = calendar
    question(r)
    profile = r.app.native_read
    r.app.close()
    r.app = r.reopen(profile)
    r.now[0] += 180000
    r.model.replies = [WRITE, "ok"]
    run(r, "上午九点")
    assert LOCAL in deliver(r).text


@pytest.mark.parametrize("change", ["withdraw_source", "withdraw_answer", "revoke", "expire"])
def test_revalidate_both_messages_after_the_model_has_staged_the_order(calendar, change):
    r = calendar
    question(r)
    r.now[0] += 1000

    def alter():
        if change == "revoke":
            r.app.grant(ROOM, ALICE, {"history.read"})
        elif change == "expire":
            r.now[0] += 300_000
        else:
            r.app.exclude(ROOM, "first" if change == "withdraw_source" else "answer")
        return "已设好"

    r.model.replies = [WRITE, alter]
    run(r, "上午九点", key="answer")
    assert len(r.model.calls) == 2
    assert not r.app.jobs(ROOM, ALICE)


@pytest.mark.parametrize(
    "issue",
    [
        "expired",
        "wrong_quote",
        "late_receipt",
        "uncertain",
        "other_actor",
        "other_group",
        "intervening",
        "excluded",
        "different_grants",
        "cancelled",
        "question",
        "bare_task",
        "new_turn",
    ],
)
def test_unconfirmed_stale_interrupted_or_ambiguous_answer_is_not_authority(calendar, issue):
    r = calendar
    missing_text = issue == "bare_task"
    body = "明早九点提醒我" if missing_text else "明天提醒我开会"
    r.model.replies = [tools(("ask", "schedule", {"op": "create"})), "请补充。"]
    source = run(r, body, key="first")
    if issue != "late_receipt":
        deliver(r, "uncertain" if issue == "uncertain" else "confirmed")
    r.now[0] += 310000 if issue == "expired" else 1000
    if issue == "other_group":
        r.app.configure(OTHER, enabled=True)
    if issue == "different_grants":
        r.app.grant(ROOM, ALICE, {"history.read"})
    if issue == "excluded":
        r.app.exclude(ROOM, "first")
    if issue == "intervening":
        r.app.receive(ROOM, Message("other", "bob", "在吗", r.now[0]))
    if issue == "new_turn":
        readonly_followup(r, r.app.receive(ROOM, Message("other", ALICE, "先不说这个", r.now[0])))
    target = OTHER if issue == "other_group" else ROOM
    actor = "bob" if issue == "other_actor" else ALICE
    answer = {"cancelled": "九点，先别设", "question": "上午九点？", "bare_task": "开会"}.get(
        issue, "上午九点"
    )
    event = Message(
        "second", actor, answer, r.now[0], True, reply_to=source if issue == "wrong_quote" else ""
    )
    rid = r.app.receive(target, event)
    if issue == "late_receipt":
        deliver(r)
    r.model.replies = [WRITE, "我还需要确认一下。"]
    assert r.app.work_one() == rid
    assert not r.app.jobs(ROOM, ALICE) and not r.app.jobs(target, actor)
    assert last_tool(r)["safe_code"] != "ok"
    assert "已设置" not in deliver(r, scope=target).text


@pytest.mark.parametrize(
    "first,answer",
    [
        ("明早九点提醒我", "好的"),
        ("明早九点提醒我", "嗯，收到"),
        ("明早九点提醒我", "叫我小明"),
        ("明天提醒我开会", "后天上午九点"),
        ("明天提醒我开会", "每周三上午九点"),
        ("明天提醒我开会", "九点，别设了"),
        ("明天提醒我开会", "上午九点还是十点"),
        ("提醒我每月四号晚上发月报", "明天上午九点"),
    ],
)
def test_quoted_casual_or_conflicting_reply_is_not_a_delegation(calendar, first, answer):
    r = calendar
    receipt = question(r, first)
    r.now[0] += 1000
    r.model.replies = [WRITE, "我还需要确认一下。"]
    run(r, answer, reply_to=receipt.item)
    assert not r.app.jobs(ROOM, ALICE)
    assert last_tool(r)["safe_code"] != "ok"
    assert "已设置" not in deliver(r).text


@pytest.mark.parametrize("case", ["withdraw", "expired", "wrong_time", "no_tool"])
def test_supplement_cannot_bypass_stop_or_change_the_delegation(calendar, case):
    r = calendar
    question(r)
    r.now[0] += 1000
    rid = receive(r, "上午九点")
    if case == "withdraw":
        receive(r, "不要再提醒我开会了", key="stop")
    if case == "expired":
        r.now[0] += 299002
    wrong = tools(("wrong", "schedule", dict(ORDER, trigger={"kind": "at", "local": "2026-12-21 08:00"})))
    r.model.replies = [{"wrong_time": wrong, "no_tool": "我会提醒你"}.get(case, WRITE), "已经设好了"]
    r.app.work_one()
    assert not r.app.jobs(ROOM, ALICE)
    assert r.app.status(ROOM, ALICE, rid)["reason"] != "create"


@pytest.mark.parametrize(
    "text,rule,clock",
    [
        ("每个月4号提醒发月报", MONTH, "09:00"),
        ("以后每月四号提醒我发月报", MONTH, "09:00"),
        ("提醒我每个月4号发月报", MONTH, "09:00"),
        (
            "提醒我每个月 4 号晚上九点发月报",
            dict(MONTH, trigger=dict(MONTH["trigger"], hour=21, minute=0)),
            "21:00",
        ),
        ("每月 4 号提醒我发月报", MONTH, "09:00"),
        (
            "每月4号晚上九点提醒我发月报",
            dict(MONTH, trigger=dict(MONTH["trigger"], hour=21, minute=0)),
            "21:00",
        ),
    ],
)
def test_recurrence_schema_restart_and_delivery_are_consistent(calendar, text, rule, clock):
    r = calendar
    r.model.replies = [tools(("create", "schedule", rule)), "等系统确认。"]
    rid = run(r, text)
    assert receive(r, text) == rid and r.app.work_one() is None
    tool = next(t["function"] for t in r.model.calls[0]["tools"] if t["function"]["name"] == "schedule")
    assert "monthly" in tool["parameters"]["properties"]["trigger"]["properties"]["kind"]["enum"]
    assert "09:00" in tool["parameters"]["properties"]["trigger"]["description"]
    assert "2027-01-04 " + clock in deliver(r).text
    [job] = r.app.jobs(ROOM, ALICE)
    r.now[0] = job.next_at - 1
    assert r.app.register_due() == 0
    r.app.close()
    r.app = r.reopen()
    r.now[0] += 1
    assert r.app.register_due() == 1
    r.app.close()
    r.app = r.reopen()
    assert r.app.register_due() == 0
    assert "发月报" in deliver(r).text and not r.app.delivery.claim(ROOM, "desk")
    assert display(r.app.jobs(ROOM, ALICE)[0].next_at) == "2027-02-04 " + clock
    assert len(r.model.calls) == 2
