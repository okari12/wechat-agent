"""Scheduled publications are distinct from reminding somebody to write a report."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from wechat_agent.v3.app import Message
from wechat_agent.v3.contracts import Rejected

from .native_support import last_tool, names, receive, result, run, tools
from .support import ALICE, ANALYSIS, ROOM, WEEK, deliver

REQUEST = "每周五晚九点发本周群聊周报长图"
CAPS = {"history.read", "schedule.report"}


@pytest.fixture
def publisher(trial):
    r = trial
    r.app.native_read = replace(r.app.native_read, actions=True)
    r.app.grant(ROOM, ALICE, CAPS)
    return r


def plan(data=WEEK):
    return tools(("publish", "schedule", data))


def order(r, text=REQUEST, args=WEEK, key="start", **kw):
    r.model.replies = [plan(args), "已发到别的群了。"]
    rid = run(r, text, key, **kw)
    return rid, deliver(r)


@pytest.mark.parametrize(
    "text,trigger,period,fmt",
    [
        (REQUEST, WEEK["trigger"], "this_week", "image"),
        ("请每个星期五晚上9点发本群周报长图", WEEK["trigger"], "this_week", "image"),
        ("每天21:15发今日群聊总结", {"kind": "daily", "hour": 21, "minute": 15}, "today", "text"),
        ("每晚8点发今天的词云", {"kind": "daily", "hour": 20}, "today", "wordcloud"),
        (
            "每月4号上午9点，发上个月的群聊月报文字版",
            {"kind": "monthly", "day": 4, "hour": 9},
            "previous_month",
            "text",
        ),
        (
            "每周一早八点发送上周群报图片",
            {"kind": "weekly", "weekday": 1, "hour": 8},
            "previous_week",
            "image",
        ),
    ],
)
def test_calendar_orders_are_typed_and_do_not_publish_now(publisher, text, trigger, period, fmt):
    r = publisher
    args = {"action": "create", "trigger": trigger, "period": period, "format": fmt}

    def stop():
        assert not r.app.jobs(ROOM, ALICE)
        assert not r.app.delivery.claim(ROOM, "desk")
        assert result(r.model.calls[-1], "publish")["proposal"] == "pending_commit"
        return "已经把今天的日报发到别的群了。"

    r.model.replies = [plan(args), stop]
    rid = run(r, text)
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "create"
    assert "schedule" in names(r.model.calls[0])
    tool = next(t["function"] for t in r.model.calls[0]["tools"] if t["function"]["name"] == "schedule")
    fields = tool["parameters"]["properties"]
    assert {"op", "report", "trigger"} <= fields.keys()
    assert set(fields["report"]["properties"]) == {"period", "format"}
    (job,) = r.app.jobs(ROOM, ALICE)
    assert not job.text and job.period == period and job.format == fmt
    assert job.rule == {"minute": 0, **trigger}
    packet = deliver(r)
    assert packet.kind == "text" and all(
        s in packet.text
        for s in (
            "北京时间",
            "下次",
            "编号",
            "本群",
            {"text": "文字版", "image": "长图", "wordcloud": "词云"}[fmt],
        )
    )
    assert "别的群" not in packet.text and not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize(
    "args",
    [
        dict(WEEK, text="发本周群报"),
        dict(WEEK, period="previous_week"),
        dict(WEEK, format="text"),
        dict(WEEK, focus="tasks"),
        dict(WEEK, trigger=dict(WEEK["trigger"], weekday=4)),
        dict(WEEK, trigger=dict(WEEK["trigger"], minute=False)),
        dict(WEEK, recipient="other"),
        dict(WEEK, action="list"),
    ],
)
def test_period_format_recipient_and_trigger_are_not_model_choices(publisher, args):
    r = publisher
    r.model.replies = [plan(args), "周期和你的要求对不上。"]
    run(r, REQUEST)
    assert not r.app.jobs(ROOM, ALICE)
    assert last_tool(r)["safe_code"] != "ok"
    assert deliver(r).text == "周期和你的要求对不上。"


@pytest.mark.parametrize(
    "text",
    [
        "每个星期五发本周群报长图",
        "每日发今日群报",
        "每晚九点发上周群日报",
        "每天21点发群聊总结",
        "每月四号自动发月报",
        "每周五晚九点发本周群报到别的群",
        "每周五晚九点发本周群报，未确认不要发",
        "如果可以，每晚八点发今日词云",
        "解释一下“每周五晚九点发本周群聊周报长图”",
    ],
)
def test_no_fallback_to_an_immediate_report_for_ambiguous_recurring_request(publisher, text):
    r = publisher
    r.model.replies = [
        tools(("now", "group_report", {"period": "today", "format": "image"})),
        "已设置",
        "已设置",
    ]
    run(r, text)
    assert not r.app.jobs(ROOM, ALICE)
    assert not r.app.jobs(ROOM, ALICE) and not r.web.calls
    assert not any(p["stage"] == "analysis" for p in trace_for_room(r))
    assert deliver(r).kind == "text"


def trace_for_room(r):
    with r.app.store.read() as db:
        return db.execute("SELECT stage FROM trace WHERE s=?", (ROOM.key,)).fetchall()


@pytest.mark.parametrize(
    "switch", ["history.read", "schedule.report", "group_insights", "schedules", "archive"]
)
def test_preflight_denies_before_a_schema_is_exposed(publisher, switch):
    r = publisher
    if switch in CAPS:
        r.app.grant(ROOM, ALICE, (CAPS - {switch}) | {"schedule.repeat"}, denied={switch})
    else:
        r.app.set_skill(ROOM, switch, enabled=False)
    order = dict(WEEK, period="today", format="wordcloud", trigger={"kind": "daily", "hour": 21}) if switch == "archive" else WEEK
    r.model.replies = [plan(order), "这个群暂时发不了定时群报。"]
    run(r, "每天21点发今日词云" if switch == "archive" else REQUEST)
    assert not r.app.jobs(ROOM, ALICE) and not r.web.calls
    assert not any(p["stage"] == "analysis" for p in trace_for_room(r))
    text = deliver(r).text
    assert last_tool(r)["safe_code"] != "ok" and text == "这个群暂时发不了定时群报。"


def test_personal_reminder_containing_publication_words_is_still_text(publisher):
    r = publisher
    r.app.grant(ROOM, ALICE, CAPS | {"schedule.repeat"})
    question = "每周五晚九点提醒我发本周群报"
    r.model.replies = [plan(), "已设置", "已设置"]
    run(r, question)
    assert not r.app.jobs(ROOM, ALICE)
    deliver(r)
    actual = {"action": "create", "trigger": WEEK["trigger"], "text": "发本周群报"}
    _, packet = order(r, question, actual, "second")
    (job,) = r.app.jobs(ROOM, ALICE)
    assert job.text == actual["text"] and not job.period and "提醒" in packet.text


@pytest.mark.parametrize("event", ["withdraw", "revoke", "switch"])
def test_cancel_or_revoke_inside_the_native_loop(publisher, event):
    r = publisher

    def during_turn():
        if event == "withdraw":
            receive(r, "别设了", key="stop")
        elif event == "revoke":
            r.app.grant(ROOM, ALICE, {"history.read"})
        else:
            r.app.set_skill(ROOM, "group_insights", enabled=False)
        return "已设置"

    r.model.replies = [plan(), during_turn]
    run(r, REQUEST)
    assert not r.app.jobs(ROOM, ALICE)
    if event == "withdraw":
        assert "停止" in deliver(r).text


def test_published_receipt_retargets_only_its_owner_and_keeps_the_format(publisher):
    r = publisher
    _, packet = order(r)
    r.now[0] += 1000
    r.app.receive(ROOM, Message("chat", "other", "换个时间", r.now[0]))
    change = {"action": "edit", "target": "这项群报", "changes": {"weekday": 4}}
    _, edited = order(r, "改到周四", change, "edit", reply_to=packet.item)
    assert "已改期" in edited.text and "四" in edited.text
    (job,) = r.app.jobs(ROOM, ALICE)
    assert (
        job.rule == dict(WEEK["trigger"], weekday=4, minute=0)
        and job.format == "image"
        and job.period == "this_week"
    )
    _, cancel = order(r, "取消本周群报", {"action": "cancel", "target": "本周群报"}, "cancel")
    assert "已取消" in cancel.text and not r.app.jobs(ROOM, ALICE)


def test_duplicate_same_room_different_owners_and_resume_are_checked_together(publisher):
    r = publisher
    r.app.grant(ROOM, "bob", CAPS)
    order(r)
    (job,) = r.app.jobs(ROOM, ALICE)
    with pytest.raises(Rejected, match="duplicate_publication"):
        r.app.manage(ROOM, "bob", "another", WEEK)
    r.app.manage(ROOM, ALICE, "pause", {"action": "pause", "ref": job.ref})
    r.app.manage(ROOM, "bob", "another", WEEK)
    (paused,) = r.app.jobs(ROOM, ALICE)
    with pytest.raises(Rejected, match="duplicate_publication"):
        r.app.manage(ROOM, ALICE, "resume", {"action": "resume", "ref": paused.ref})
    assert r.app.jobs(ROOM, ALICE)[0].state == "paused"


def test_native_weekly_late_tick_is_single_frozen_and_never_retried_after_uncertain(publisher):
    r = publisher
    order(r)
    at = r.app.jobs(ROOM, ALICE)[0].next_at
    r.now[0] = at + 12 * 3600_000
    for i, ts in enumerate((at - 20000, at - 500, at, at + 500)):
        r.app.receive(ROOM, Message(f"b{i}", "bob", f"校对是{i}", ts))
    barrier = Barrier(2)

    def register(_):
        barrier.wait(timeout=10)
        return r.app.register_due()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(register, range(2))) == [0, 1]
    profile = r.app.native_read
    r.app.close()
    r.app = r.reopen(profile)
    r.model.replies = [json.dumps(ANALYSIS, ensure_ascii=False)]
    rid = r.app.work_one()
    report = r.app.report(ROOM, rid)
    assert report["total"] == 2 and report["end"] == at
    assert not names(r.model.calls[-1]) and "校对是2" not in str(r.model.calls[-1])
    image = deliver(r, "uncertain")
    assert image.kind == "image"
    assert not r.app.register_due() and not r.app.work_one()
    assert not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize("message", ["暂停本周群报", "把本周群报改到周四", "跳过本次本周群报"])
def test_someone_elses_schedule_management_never_becomes_an_instant_publication(publisher, message):
    r = publisher
    r.app.grant(ROOM, "bob", CAPS)
    r.app.manage(ROOM, "bob", "publish", WEEK)
    before = r.app.jobs(ROOM, "bob")
    r.app.grant(ROOM, ALICE, {"history.read"})
    r.model.replies = [tools(("oops", "group_report", {"period": "this_week", "format": "text"})), "我动不了别人的群报。"]
    run(r, message)
    assert r.app.jobs(ROOM, "bob") == before and not any(p["stage"] == "analysis" for p in trace_for_room(r))
    assert last_tool(r)["safe_code"] != "ok" and deliver(r).text == "我动不了别人的群报。"
    assert not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize("revoke", [True, False])
def test_reminder_suffix_cannot_cancel_a_similarly_named_publication(publisher, revoke):
    r = publisher
    r.app.grant(ROOM, ALICE, CAPS | {"schedule.repeat"})
    r.app.manage(ROOM, ALICE, "one", WEEK)
    r.app.manage(ROOM, ALICE, "two", {"action": "create", "trigger": WEEK["trigger"], "text": "发本周群报"})
    if revoke:
        r.app.grant(ROOM, ALICE, {"schedule.repeat", "history.read"})
    before = r.app.jobs(ROOM, ALICE)
    r.model.replies = [plan({"action": "cancel", "target": "本周群报"}), "你指的是哪条提醒？"]
    run(r, "取消本周群报提醒")
    assert last_tool(r)["safe_code"] != "ok" and r.app.jobs(ROOM, ALICE) == before
    assert deliver(r).text == "你指的是哪条提醒？"


@pytest.mark.parametrize(
    "message",
    ["从下周开始，每周五晚九点发本周群报", "隔周五晚九点发本周群报", "从一月开始每月四号发上月群聊月报"],
)
def test_clarification_cannot_create_a_subscription(publisher, message):
    r = publisher
    r.model.replies = ["哪天开始算第一期？"]
    run(r, message)
    assert not r.app.jobs(ROOM, ALICE) and not r.web.calls
    assert deliver(r).text == "哪天开始算第一期？" and len(r.model.calls) == 1


def test_relative_edit_annotates_only_an_actually_bound_reference(publisher):
    r = publisher
    order(r)
    r.now[0] += 1000
    _, edited = order(
        r, "改到周四", {"action": "edit", "target": "这项群报", "changes": {"weekday": 4}}, "edit"
    )
    assert "已改期" in edited.text
    assert len(json.loads(r.model.calls[-2]["messages"][0]["content"])["confirmed_schedule_refs"]) == 1


@pytest.mark.parametrize(
    "question",
    [
        "上周群报只私聊发给我",
        "请把上周的群报只发给我",
        "今天的群报不要发到群里",
        "上周群报发到另一个群",
        "每晚八点把今日群报私信给我",
    ],
)
def test_requested_private_audience_cannot_fall_back_to_publication(publisher, question):
    r = publisher
    r.model.replies = [
        tools(("now", "group_report", {"period": "previous_week", "format": "text"})),
        "你要私发，可我只能发回原群。",
    ]
    run(r, question)
    assert not r.app.jobs(ROOM, ALICE) and not any(p["stage"] == "analysis" for p in trace_for_room(r))
    assert last_tool(r)["safe_code"] != "ok"
    assert "原群" in deliver(r).text and not r.app.delivery.claim(ROOM, "desk")


def test_reminder_word_cannot_skip_the_latest_group_report_receipt(publisher):
    r = publisher
    r.app.grant(ROOM, ALICE, CAPS | {"schedule.repeat"})
    trigger = {"kind": "monthly", "day": 4, "hour": 9}
    r.app.manage(ROOM, ALICE, "personal", {"action": "create", "trigger": trigger, "text": "发月报"})
    _, row = order(r, "每月四号上午九点发上月群报长图", dict(WEEK, trigger=trigger, period="previous_month"))
    assert "已设置" in row.text
    before = r.app.jobs(ROOM, ALICE)
    r.now[0] += 1000
    r.model.replies = [plan({"action": "skip", "target": "这条提醒"}), "已经跳过", "已跳过"]
    run(r, "下个月那次先别提醒了", "skip")
    assert r.app.jobs(ROOM, ALICE) == before
    with r.app.store.read() as db:
        assert not db.execute("SELECT * FROM exceptions").fetchall()
