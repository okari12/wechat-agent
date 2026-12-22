"""A command can only act on a visible list. A receipt can only resolve its own occurrence."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from wechat_agent.v3.app import Message
from wechat_agent.v3.scheduling.calendar import display

from .native_support import last_tool, receive, run, tools
from .support import ALICE, MONTH, ROOM, deliver


@pytest.fixture
def ready(trial):
    r = trial
    r.app.native_read = replace(r.app.native_read, actions=True)
    r.app.grant(ROOM, ALICE, {"history.read", "schedule.repeat"})
    r.app.manage(ROOM, ALICE, "month", MONTH)
    return r


def propose(**values):
    return tools(("write", "schedule", values))


def restart(r):
    connection = r.app.native_read
    r.app.close()
    r.app = r.reopen(connection)


def stage_list(r, key):
    r.model.replies = [propose(action="list"), "placeholder"]
    run(r, "看下我的提醒", key=key)
    packet = r.app.delivery.claim(ROOM, "desk")
    assert packet and r.app.delivery.begin(ROOM, "desk", packet.attempt)
    return packet


@pytest.mark.parametrize("when", ["before", "after", "during", "after_restart", "old_event"])
def test_a_late_confirmation_in_the_same_millisecond_cannot_retarget_an_ordinal(ready, when):
    r = ready

    def confirm(packet):
        assert r.app.delivery.receipt(ROOM, "desk", packet.attempt, "confirmed") == "confirmed"

    first = stage_list(r, "old")
    assert "1. 发月报" in first.text
    confirm(first)
    r.app.manage(
        ROOM,
        ALICE,
        "drink",
        {"action": "create", "text": "喝水", "trigger": {"kind": "at", "after_minutes": 10}},
    )
    r.now[0] += 5000
    pending = stage_list(r, "new")
    assert "1. 喝水" in pending.text and "2. 发月报" in pending.text
    if when in ("before", "old_event"):
        confirm(pending)
    rid = r.app.receive(
        ROOM,
        Message("choice", ALICE, "取消第一个", r.now[0] - 500 if when == "old_event" else r.now[0], True),
    )
    if when == "after_restart":
        restart(r)
    if when in ("after", "after_restart"):
        confirm(pending)

    def write():
        if when == "during":
            confirm(pending)
        return propose(action="cancel", target="第一个")

    r.model.replies = [write, "请核对要取消的是哪条。"]
    assert r.app.work_one() == rid
    jobs = {j.text for j in r.app.jobs(ROOM, ALICE)}
    assert jobs == ({"发月报"} if when == "before" else {"发月报", "喝水"})
    assert ("已取消" in deliver(r).text) == (when == "before")


def test_expired_submission_cannot_consume_next_month_on_restart_or_steal_its_receipt(ready):
    r = ready
    (first,) = r.app.jobs(ROOM, ALICE)
    r.now[0] = first.next_at
    assert r.app.register_due() == 1
    previous = r.app.delivery.claim(ROOM, "desk")
    assert r.app.delivery.begin(ROOM, "desk", previous.attempt)
    (second,) = r.app.jobs(ROOM, ALICE)
    assert display(second.next_at) == "2027-02-04 09:00"
    r.now[0] = second.next_at + 60_000
    restart(r)
    other = r.reopen(r.app.native_read)
    barrier = Barrier(2)

    def scan(app):
        barrier.wait(timeout=3)
        return app.register_due()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(scan, [r.app, other])) == [0, 1]

    def issued():
        with r.app.store.read() as db:
            return [
                tuple(x)
                for x in db.execute(
                    "SELECT r.occurrence,o.state FROM runs r JOIN outbox o ON o.run=r.id AND o.s=r.s "
                    "WHERE r.s=? AND r.job=? ORDER BY r.occurrence",
                    (ROOM.key, first.id),
                )
            ]

    assert issued() == [(first.next_at, "uncertain"), (second.next_at, "pending")]
    assert other.delivery.receipt(ROOM, "desk", previous.attempt, "confirmed") == "confirmed"
    assert issued() == [(first.next_at, "confirmed"), (second.next_at, "pending")]
    assert "发月报" in deliver(r).text
    assert issued() == [(first.next_at, "confirmed"), (second.next_at, "confirmed")]
    assert display(other.jobs(ROOM, ALICE)[0].next_at) == "2027-03-04 09:00"
    assert not r.model.calls and not other.delivery.claim(ROOM, "desk")


def change(r, text, action, *, target="发月报", key="control", stop="已设置", **fields):
    r.model.replies = [propose(action=action, target=target, **fields), stop]
    return run(r, text, key=key)


def exceptions(r):
    with r.app.store.read() as db:
        return [
            row[0]
            for row in db.execute(
                "SELECT occurrence FROM exceptions WHERE s=? ORDER BY occurrence", (ROOM.key,)
            )
        ]


@pytest.mark.parametrize("initial", ["pending", "leased", "restart"])
@pytest.mark.parametrize("slot", ["本次", "下次", ""])
def test_current_and_next_have_independent_targets_and_skip_at_most_one(ready, initial, slot):
    r = ready
    current = r.app.jobs(ROOM, ALICE)[0].next_at
    r.now[0] = current + 500
    assert r.app.register_due() == 1
    pending = None
    if initial == "leased":
        pending = r.app.delivery.claim(ROOM, "desk")
        assert pending and "发月报" in pending.text
    if initial == "restart":
        restart(r)
    (job,) = r.app.jobs(ROOM, ALICE)
    fields = {"occurrence": "pending" if slot == "本次" else "next"} if slot else {}
    rid = change(r, "跳过" + slot + "发月报", "skip", **fields)
    actual = r.app.status(ROOM, ALICE, rid)
    assert actual["reason"] == ("skip" if slot else "ambiguous_occurrence")
    if slot:
        assert exceptions(r) == [current if slot == "本次" else job.next_at]
    else:
        assert exceptions(r) == []
    (next_job,) = r.app.jobs(ROOM, ALICE)
    assert next_job.id == job.id
    assert (next_job.next_at > job.next_at) == (slot == "下次")
    if pending:
        assert r.app.delivery.begin(ROOM, "desk", pending.attempt) == (slot != "本次")
        if slot != "本次":
            assert r.app.delivery.receipt(ROOM, "desk", pending.attempt, "confirmed") == "confirmed"
    elif slot != "本次":
        assert deliver(r).text == "定时提醒 · 发月报"
    response = deliver(r).text
    if slot:
        assert "已跳过" in response and display(current if slot == "本次" else job.next_at) in response
    else:
        assert response and "已跳过" not in response and last_tool(r)["safe_code"] == "ambiguous_occurrence"
    assert not r.app.delivery.claim(ROOM, "desk")
    restart(r)
    r.now[0] = job.next_at
    assert r.app.register_due() == int(slot != "下次")
    if slot != "下次":
        assert deliver(r).text == "定时提醒 · 发月报"
    assert not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize("state", ["begun", "uncertain", "confirmed", "begun_between"])
def test_a_skip_never_undoes_a_send_permit_or_changes_its_receipt(ready, state):
    r = ready
    r.now[0] = r.app.jobs(ROOM, ALICE)[0].next_at
    assert r.app.register_due() == 1
    (job,) = r.app.jobs(ROOM, ALICE)
    pending = r.app.delivery.claim(ROOM, "desk")

    def begin():
        assert r.app.delivery.begin(ROOM, "desk", pending.attempt)
        return "已跳过这次"

    if state != "begun_between":
        begin()
    if state in ("uncertain", "confirmed"):
        r.app.delivery.receipt(ROOM, "desk", pending.attempt, state)
    rid = change(r, "跳过本次发月报", "skip", occurrence="pending", stop=begin if state == "begun_between" else "这条可能已经在发了。")
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "stale_job"
    assert r.app.jobs(ROOM, ALICE) == [job] and not exceptions(r)
    if state in ("begun", "begun_between"):
        assert r.app.delivery.receipt(ROOM, "desk", pending.attempt, "confirmed") == "confirmed"
    assert "已跳过" not in deliver(r).text


def test_native_edit_preserves_unmentioned_fields_and_the_original_identity(ready):
    r = ready
    (first,) = r.app.jobs(ROOM, ALICE)
    change(r, "把发月报的提醒改到下午三点半", "edit", changes={"hour": 15, "minute": 30})
    assert "15:30" in deliver(r).text
    change(r, "请把发月报改到每个月五号", "edit", changes={"day": 5}, key="move")
    assert "已改期" in deliver(r).text
    (job,) = r.app.jobs(ROOM, ALICE)
    assert job.id == first.id and job.revision == 3
    assert display(job.next_at) == "2027-01-05 15:30"
    restart(r)
    r.now[0] = first.next_at
    assert not r.app.register_due()
    r.now[0] = job.next_at
    assert r.app.register_due() == 1 and not r.app.register_due()
    assert deliver(r).text == "定时提醒 · 发月报"
    assert not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize(
    "args",
    [
        {"changes": {"day": 32}},
        {"changes": {"day": 5, "hour": 25}},
        {"changes": {"day": 5.0}},
        {"changes": {"day": True}},
        {"changes": {"day": 5}, "owner": "bob"},
        {"changes": {"day": 5}, "scope": "else"},
        {"changes": {"day": 5}, "ref": "ignored"},
        {"trigger": {"kind": "monthly", "day": 5}},
    ],
)
def test_only_valid_typed_deltas_and_owned_handles_are_accepted(ready, args):
    r = ready
    original = r.app.jobs(ROOM, ALICE)
    change(r, "把发月报改到每月5号", "edit", **args)
    assert r.app.jobs(ROOM, ALICE) == original
    assert "已改" not in deliver(r).text


@pytest.mark.parametrize(
    "phrase",
    [
        "不要把发月报改到每月5号",
        "解释一下“把发月报改到每月5号”",
        "如果把发月报改到每月5号会怎样？",
        "把发月报改到每月5号再取消",
    ],
)
def test_invalid_edits_do_not_change_the_job_or_receive_a_success_message(ready, phrase):
    r = ready
    original = r.app.jobs(ROOM, ALICE)
    change(r, phrase, "edit", changes={"day": 5})
    assert r.app.jobs(ROOM, ALICE) == original
    assert "已改" not in deliver(r).text


def test_implicit_edit_can_use_the_models_typed_delta(ready):
    r = ready
    first, = r.app.jobs(ROOM, ALICE)
    change(r, "把发月报往后推一小时", "edit", changes={"hour": 10})
    assert "已改期" in deliver(r).text
    job, = r.app.jobs(ROOM, ALICE)
    assert job.id == first.id and job.revision == first.revision + 1
    assert job.next_at == first.next_at + 3_600_000


def test_no_proposal_no_edit_on_text_only_reply(ready):
    r = ready
    original = r.app.jobs(ROOM, ALICE)
    r.model.replies = ["具体改哪一条？"]
    rid = run(r, "把发月报改到每月5号")
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "answer"
    assert deliver(r).text == "具体改哪一条？"
    assert r.app.jobs(ROOM, ALICE) == original and len(r.model.calls) == 1


def test_replacement_with_the_same_name_before_tool_call_does_not_rebind_the_target(ready):
    r = ready
    (first,) = r.app.jobs(ROOM, ALICE)

    def switch():
        r.app.manage(ROOM, ALICE, "drop", {"action": "cancel", "ref": first.ref})
        r.app.manage(ROOM, ALICE, "new", MONTH)
        return propose(action="edit", target="发月报", changes={"day": 5})

    r.model.replies = [switch, "我得重新核对。"]
    run(r, "把发月报改到每月5号")
    (new,) = r.app.jobs(ROOM, ALICE)
    assert new.id != first.id and new.rule["day"] == 4
    assert "已改" not in deliver(r).text


@pytest.mark.parametrize("text", ["看看我现在有哪些提醒", "我现在还有哪些提醒？", "列出我目前在本群的提醒"])
def test_dynamic_list_request_is_proven_by_the_current_owner_not_an_older_dialogue(ready, text):
    r = ready
    change(r, "取消发月报", "cancel", key="drop")
    assert "已取消" in deliver(r).text
    r.model.replies = [propose(action="list"), "错误答案"]
    run(r, text, key="check")
    assert "没有进行中" in deliver(r).text


def test_a_send_completed_after_skip_was_requested_cannot_silently_consume_the_following_period(ready):
    r = ready
    r.now[0] = r.app.jobs(ROOM, ALICE)[0].next_at
    assert r.app.register_due()
    (job,) = r.app.jobs(ROOM, ALICE)
    rid = receive(r, "跳过发月报")
    assert deliver(r).text == "定时提醒 · 发月报"
    r.model.replies = [propose(action="skip", target="发月报"), "这次操作没成功。"]
    assert r.app.work_one() == rid
    assert not exceptions(r) and r.app.jobs(ROOM, ALICE) == [job]
    assert "已跳过" not in deliver(r).text


def test_an_edit_cannot_silently_ignore_an_explicit_change_of_cadence(ready):
    r = ready
    original = r.app.jobs(ROOM, ALICE)
    change(r, "把发月报改到每天早上8点", "edit", changes={"kind": "daily", "hour": 8, "minute": 0})
    assert "已改" not in deliver(r).text and r.app.jobs(ROOM, ALICE) == original


@pytest.mark.parametrize("restart_before", [False, True])
def test_a_same_name_replacement_before_claim_cannot_inherit_the_original_request(ready, restart_before):
    r = ready
    (original,) = r.app.jobs(ROOM, ALICE)
    rid = receive(r, "取消发月报")
    other = r.reopen(r.app.native_read)
    other.manage(ROOM, ALICE, "drop", {"action": "cancel", "ref": original.ref})
    other.manage(ROOM, ALICE, "new", MONTH)
    if restart_before:
        restart(r)
    r.model.replies = [propose(action="cancel", target="发月报"), "请核对要取消的是哪条。"]
    assert r.app.work_one() == rid
    (fresh,) = r.app.jobs(ROOM, ALICE)
    assert fresh.id != original.id and "已取消" not in deliver(r).text
    assert original.ref not in str(r.model.calls) and fresh.ref not in str(r.model.calls)
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "stale_job"
    with r.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM schedule_inputs WHERE run=?", (rid,)).fetchone()


@pytest.mark.parametrize(
    "command,stop",
    [
        ("取消发月报", "别取消了"),
        ("把发月报改到每月5号", "先别改了"),
        ("跳过发月报", "算了，先别跳过了"),
        ("每个月10号提醒喝茶", "别设了"),
        ("明早九点提醒我开会", "别设了"),
        ("明早九点叫醒我", "先别设置了"),
        ("明天上午9点给我提个醒：去开会", "别设了"),
        ("介绍一下月球，另外明早九点叫醒我", "别设了"),
    ],
)
def test_explicit_withdrawal_during_collection_never_reaches_the_model(ready, command, stop):
    r = ready
    original = r.app.jobs(ROOM, ALICE)
    r.app.merge_ms = 1000
    rid = receive(r, command)
    r.now[0] += 300
    child = receive(r, stop, key="withdraw")
    assert rid != child and r.app.status(ROOM, ALICE, rid)["state"] == "cancelled"
    assert "停止" in deliver(r).text
    r.now[0] += 5000
    assert not r.app.work_one() and not r.model.calls and r.app.jobs(ROOM, ALICE) == original


def test_skip_ambiguity_cannot_disappear_after_a_console_skips_the_pending_occurrence(ready):
    r = ready
    instant = r.app.jobs(ROOM, ALICE)[0].next_at
    r.now[0] = instant + 500
    assert r.app.register_due()
    (target,) = r.app.jobs(ROOM, ALICE)
    rid = receive(r, "跳过发月报")
    r.app.manage(ROOM, ALICE, "this", {"action": "skip", "ref": target.ref, "occurrence": instant})
    r.model.replies = [propose(action="skip", target="发月报"), "这次操作没成功。"]
    assert r.app.work_one() == rid
    assert r.app.jobs(ROOM, ALICE) == [target] and exceptions(r) == [instant]
    assert "已跳过" not in deliver(r).text


@pytest.mark.parametrize("previous", ["leased", "before_submit", "begun", "console"])
def test_a_superseded_receipt_cannot_be_submitted_after_a_newer_confirmation(ready, previous):
    r = ready
    rid = change(r, "把发月报改到每月5号", "edit", changes={"day": 5})
    pending = r.app.delivery.claim(ROOM, "desk")
    assert "已改期" in pending.text
    if previous == "before_submit":
        r.app.delivery.receipt(ROOM, "desk", pending.attempt, "before_submit")
    if previous == "begun":
        assert r.app.delivery.begin(ROOM, "desk", pending.attempt)
    if previous == "console":
        (job,) = r.app.jobs(ROOM, ALICE)
        r.app.manage(ROOM, ALICE, "other", {"action": "cancel", "ref": job.ref})
    else:
        change(r, "取消发月报", "cancel", key="cancel")
    if previous == "begun":
        assert r.app.delivery.receipt(ROOM, "desk", pending.attempt, "confirmed") == "confirmed"
    else:
        assert not r.app.delivery.begin(ROOM, "desk", pending.attempt)
    text = deliver(r).text
    assert "已改期" not in text and ("变更" if previous == "console" else "已取消") in text
    r.now[0] += 12000
    restart(r)
    assert not r.app.delivery.claim(ROOM, "desk") and not r.app.jobs(ROOM, ALICE)
    if previous in ("leased", "before_submit"):
        assert r.app.status(ROOM, ALICE, rid)["delivery"] == ["cancelled"]


def make_announcement(r):
    r.model.replies = [tools(("create", "schedule", dict(MONTH, text="上报工时"))), "ok"]
    return run(r, "每月4号提醒上报工时", key="start")


def test_short_correction_and_month_specific_skip_use_the_exact_delivered_receipt(ready):
    r = ready
    make_announcement(r)
    assert "已设置" in deliver(r).text
    r.now[0] += 2000
    restart(r)
    change(r, "改五号吧", "edit", target="这条提醒", changes={"day": 5}, key="move")
    assert "2027-01-05 09:00" in deliver(r).text
    r.now[0] += 2000
    change(r, "下个月那次先别发", "skip", target="这条提醒", occurrence="next_month", key="exception")
    assert "2027-02-05 09:00" in deliver(r).text
    month, timesheet = r.app.jobs(ROOM, ALICE)
    assert month.text == "发月报" and month.rule["day"] == 4
    assert timesheet.text == "上报工时" and timesheet.rule["day"] == 5
    change(r, "下个月那次先别发", "skip", target="这条提醒", occurrence="next_month", key="again")
    assert "已跳过" not in deliver(r).text
    assert len(exceptions(r)) == 1 and r.app.jobs(ROOM, ALICE) == [month, timesheet]


@pytest.mark.parametrize(
    "prior", ["late", "unconfirmed", "intervention", "quote", "removed", "expired", "other_actor"]
)
def test_relative_edits_need_a_visible_and_current_receipt_in_the_same_conversation(ready, prior):
    r = ready
    make_announcement(r)
    packet = None
    if prior != "late":
        packet = deliver(r, "uncertain" if prior == "unconfirmed" else "confirmed")
    r.now[0] += 500_000 if prior == "expired" else 1500
    if prior in ("intervention", "quote"):
        r.app.receive(ROOM, Message("eve", "eve", "聚餐日期改到3号？", r.now[0] - 100))
    if prior == "removed":
        r.app.exclude(ROOM, "start")
    actor = "bob" if prior == "other_actor" else ALICE
    rid = r.app.receive(
        ROOM,
        Message(
            "revision",
            actor,
            "改五号吧",
            r.now[0],
            True,
            reply_to=packet.item if prior in ("quote", "other_actor") else "",
        ),
    )
    if prior == "late":
        deliver(r)
    r.model.replies = [propose(action="edit", target="这条提醒", changes={"day": 5}), "已改"]
    assert r.app.work_one() == rid
    jobs = {j.text: j.rule["day"] for j in r.app.jobs(ROOM, ALICE)}
    assert jobs == {"发月报": 4, "上报工时": 5 if prior == "quote" else 4}
    assert ("已改期" in deliver(r).text) == (prior == "quote")


def test_cancel_and_show_remaining_produces_a_new_confirmed_selection(ready):
    r = ready
    r.app.manage(ROOM, ALICE, "water", dict(MONTH, text="喝水"))
    r.app.grant(ROOM, "bob", {"schedule.repeat"})
    r.app.manage(ROOM, "bob", "walking", dict(MONTH, text="散步"))
    r.model.replies = [tools(("cancel", "schedule", {"op": "cancel", "target": "发月报"}),
                             ("list", "schedule", {"op": "list"})), "请核实。"]
    run(r, "还有哪些？把发月报那条取消", key="combined")
    text = deliver(r).text
    assert "已取消" in text and "1. 喝水" in text and "散步" not in text
    restart(r)
    change(r, "取消第一个", "cancel", target="第一个", key="last")
    assert "已取消" in deliver(r).text and not r.app.jobs(ROOM, ALICE)
    assert [job.text for job in r.app.jobs(ROOM, "bob")] == ["散步"]


@pytest.mark.parametrize("reference", ["bare", "other_quote", "quoted_list", "explicit_reminder"])
def test_an_intervening_topic_changes_the_meaning_of_an_ordinal(ready, reference):
    r = ready
    packet = stage_list(r, "listing")
    assert r.app.delivery.receipt(ROOM, "desk", packet.attempt, "confirmed") == "confirmed"
    r.now[0] += 1500
    r.app.receive(ROOM, Message("restaurant", "bob", "两家饭店都订了，取消哪家？", r.now[0] - 200))
    target = "第一个提醒" if reference == "explicit_reminder" else "第一个"
    quote = {"other_quote": "restaurant", "quoted_list": packet.item}.get(reference, "")
    rid = r.app.receive(ROOM, Message("reply", ALICE, "取消" + target, r.now[0], True, reply_to=quote))
    r.model.replies = [propose(action="cancel", target=target), "请核对要取消的是哪条。"]
    assert r.app.work_one() == rid
    expected = reference in ("quoted_list", "explicit_reminder")
    assert (not r.app.jobs(ROOM, ALICE)) == expected
    assert ("已取消" in deliver(r).text) == expected
