"""Scheduled analysis has no access to ordinary chat tools, persona or preferences."""
import json
from datetime import datetime

import pytest

from wechat_agent.v3.contracts import Message, Rejected, Scope
from wechat_agent.v3.scheduling.calendar import CN, DAY, stamp, window

from .support import ALICE, ANALYSIS, ROOM, WEEK, ask, deliver

TRACK = {**WEEK, "trigger": {"kind": "daily", "hour": 22}, "period": "today", "focus": "track", "format": "text"}
TASKS = {**WEEK, "focus": "unresolved", "format": "text"}
CAPS = {"schedule.agent", "history.read"}
OPEN = {"source": 1, "evidence": 1, "status": "open"}


def add(rig, key, actor, text, ago=2000):
    rig.app.receive(ROOM, Message(key, actor, text, rig.now[0] - ago))


def due(rig, reply=None):
    job, = rig.app.jobs(ROOM, ALICE)
    rig.now[0] = job.next_at
    assert rig.app.register_due() == 1
    if reply is not None:
        rig.model.replies.append(reply)
    rid = rig.app.work_one()
    assert rid
    return rig.app.status(ROOM, ALICE, rid)


def test_monthly_schedule_uses_previous_calendar_month_even_on_a_late_run(rig):
    jan = stamp(datetime(2027, 1, 1, tzinfo=CN))
    assert window("previous_month", jan) == (stamp(datetime(2026, 12, 1, tzinfo=CN)), jan)
    assert window("previous_month", stamp(datetime(2028, 3, 1, tzinfo=CN))) == (
        stamp(datetime(2028, 2, 1, tzinfo=CN)), stamp(datetime(2028, 3, 1, tzinfo=CN)))
    app = rig.app
    args = dict(WEEK, trigger={"kind": "monthly", "day": 4}, period="previous_month", format="text", focus="tasks")
    app.manage(ROOM, ALICE, "monthly", args)
    job, = app.jobs(ROOM, ALICE)
    assert job.focus == "tasks"
    rig.now[0] = job.next_at + 19 * 3600_000
    app.backfill(ROOM, [Message("a", "a", "上月末校对", jan-1), Message("b", "b", "本月提交", jan)])
    assert app.register_due() == 1
    rig.model.replies = [ANALYSIS]
    run = app.work_one()
    report = app.report(ROOM, run)
    assert report["total"] == 1 and report["end"] == jan and report["topics"][0]["sources"] == ["a"]
    text = deliver(rig).text
    assert "群聊月报" in text and "2026年12月" in text and "待办" in rig.model.calls[-1]["instructions"]


def test_t05_delegation_has_separate_grant_only_reads_its_group_and_window(rig):
    with pytest.raises(Rejected, match="agent_forbidden"):
        rig.app.manage(ROOM, ALICE, "create", TASKS)
    rig.app.grant(ROOM, ALICE, CAPS)
    ask(rig, "schedule", "每周五晚上九点整理本周还没解决的问题", TASKS)
    assert "未解决" in deliver(rig).text
    different = Scope("account", "group", "elsewhere")
    rig.app.configure(different, enabled=True)
    rig.app.receive(different, Message("x", "bob", "不能带出群", rig.now[0]))
    add(rig, "a", "bob", "在哪里校对？")
    add(rig, "b", "bob", "已经超过一周", 8*DAY)
    assert due(rig, {"issues": [OPEN]})["state"] == "committed"
    payload = rig.model.calls[-1]
    assert not payload["tools"] and "在哪里校对" in str(payload)
    assert "不能带出群" not in str(payload) and "已经超过一周" not in str(payload)
    assert "在哪里校对" in deliver(rig).text
    assert due(rig)["state"] == "silent"
    assert rig.model.calls == [payload]


def test_task_progress_is_separate_from_delivery_and_preserved_after_restart(rig):
    app = rig.app
    app.grant(ROOM, ALICE, CAPS)
    app.manage(ROOM, ALICE, "track", TRACK)
    job, = app.jobs(ROOM, ALICE)
    add(rig, "question", "bob", "排班表什么时候发？")
    assert due(rig, {"issues": [OPEN]})["state"] == "committed"
    assert app.task_progress(ROOM, ALICE, job.id)["unconfirmed"] == 1
    msg = deliver(rig).text
    assert "排班表" in msg and "未解决" in msg
    rig.app = rig.reopen()
    state = rig.app.task_progress(ROOM, ALICE, job.id)
    assert state["open"] == 1 and state["unconfirmed"] == 0
    assert due(rig)["state"] == "silent" and len(rig.model.calls) == 1
    rig.now[0] += 2000
    add(rig, "proposal", "cat", "建议先发草稿。", 1000)
    assert due(rig, {"issues": [dict(OPEN, evidence=2, status="proposal")]})["state"] == "committed"
    assert "建议" in deliver(rig).text
    assert rig.app.task_progress(ROOM, ALICE, job.id)["open"] == 1
    rig.now[0] += 2000
    add(rig, "answer", "bob", "已经收到，解决了。", 1000)
    assert due(rig, {"issues": [dict(OPEN, evidence=2, status="resolved")]})["state"] == "committed"
    assert "已解决" in deliver(rig).text
    assert rig.app.task_progress(ROOM, ALICE, job.id)["open"] == 0
    assert len(rig.model.calls) == 3
    with pytest.raises(Rejected):
        rig.app.task_progress(ROOM, "bob", job.id)


@pytest.mark.parametrize("invalid", [
    {"issues": [{"source": 1, "evidence": 2, "status": "resolved"}]}, {"issues": [dict(OPEN, source=3)]},
    {"issues": [dict(OPEN, target="elsewhere")]}, {"issues": [OPEN, OPEN]}, {"action": "create"},
])
def test_bad_output_cannot_advance_the_scan_or_resolve_someone_elses_issue(rig, invalid):
    rig.app.grant(ROOM, ALICE, CAPS)
    rig.app.manage(ROOM, ALICE, "a", TRACK)
    job, = rig.app.jobs(ROOM, ALICE)
    add(rig, "q", "bob", "初稿在哪？")
    add(rig, "a", "cat", "我觉得已经解决了", 1000)
    result = due(rig, invalid)
    assert result["state"] == "failed" and result["reason"] == "invalid_progress"
    assert not rig.app.delivery.claim(ROOM, "desk")
    assert rig.app.task_progress(ROOM, ALICE, job.id)["through"] == 0
    assert due(rig, {"issues": [OPEN]})["state"] == "committed"
    assert "初稿" in deliver(rig).text


def test_no_match_and_lookup_failure_are_distinct_and_forgetting_blocks_pending_text(rig):
    rig.app.grant(ROOM, ALICE, CAPS)
    rig.app.manage(ROOM, ALICE, "a", TRACK)
    job, = rig.app.jobs(ROOM, ALICE)
    add(rig, "x", "cat", "今天天气不错")
    result = due(rig, {"issues": []})
    assert result["state"] == "silent" and result["reason"] == "no_change"
    initial = rig.app.task_progress(ROOM, ALICE, job.id)
    assert initial["through"] > 0
    rig.now[0] += 3000
    add(rig, "q", "bob", "有谁能帮忙打包？")
    def fail():
        raise TimeoutError("unavailable")
    assert due(rig, fail)["state"] == "failed"
    assert rig.app.task_progress(ROOM, ALICE, job.id) == initial
    assert due(rig, {"issues": [OPEN]})["state"] == "committed"
    rig.app.exclude(ROOM, "q")
    assert not rig.app.delivery.claim(ROOM, "desk")
    assert rig.app.task_progress(ROOM, ALICE, job.id)["open"] == 0
    assert due(rig)["state"] == "silent" and len(rig.model.calls) == 3


def test_revoke_agent_during_analysis_blocks_side_effects_and_no_auto_resume(rig):
    rig.app.grant(ROOM, ALICE, CAPS)
    rig.app.manage(ROOM, ALICE, "a", TRACK)
    add(rig, "q", "bob", "怎么申请？")
    def revoke():
        rig.app.grant(ROOM, ALICE, {"history.read", "schedule.report"})
        return {"issues": [OPEN]}
    assert due(rig, revoke)["state"] == "cancelled"
    assert not rig.app.delivery.claim(ROOM, "desk")
    rig.app.grant(ROOM, ALICE, CAPS)
    job, = rig.app.jobs(ROOM, ALICE)
    assert job.state == "paused"
    assert rig.app.task_progress(ROOM, ALICE, job.id)["through"] == 0


def test_tracking_pages_instead_of_dropping_middle_messages_and_keeps_overflow(rig):
    app = rig.app
    app.grant(ROOM, ALICE, CAPS)
    app.manage(ROOM, ALICE, "a", TRACK)
    job, = app.jobs(ROOM, ALICE)
    for i in range(251):
        add(rig, f"q{i}", "bob", f"值班表进度 {i}", 1000-i)
    rig.model.replies = [{"issues": []}, {"issues": [OPEN]}, {"issues": []}]
    assert due(rig)["state"] == "committed"
    assert "进度 80" in deliver(rig).text and len(rig.model.calls) == 3
    assert app.task_progress(ROOM, ALICE, job.id)["backlog"] == 11
    rig.app = rig.reopen()
    assert due(rig, {"issues": []})["state"] == "silent"
    assert rig.app.task_progress(ROOM, ALICE, job.id)["backlog"] == 0
    lines = [line for call in rig.model.calls for line in json.loads(call["messages"][0]["content"])["new"]]
    assert [line[-1] for line in lines] == [f"值班表进度 {i}" for i in range(251)]


def test_question_closed_in_later_batch_never_notifies_stale_open_status(rig):
    rig.app.grant(ROOM, ALICE, CAPS)
    rig.app.manage(ROOM, ALICE, "a", TRACK)
    add(rig, "q", "bob", "谁看过排班表？")
    for i in range(79):
        add(rig, f"m{i}", "tom", "聊聊天气")
    add(rig, "a", "bob", "找到排班表了，已解决。", 100)
    rig.model.replies = [{"issues": [OPEN]}, {"issues": [dict(OPEN, evidence=2, status="resolved")]}]
    assert due(rig)["state"] == "silent"
    assert not rig.app.delivery.claim(ROOM, "desk") and len(rig.model.calls) == 2


def test_pending_issue_keeps_the_final_question_in_both_model_input_and_delivery(rig):
    rig.app.grant(ROOM, ALICE, CAPS)
    rig.app.manage(ROOM, ALICE, "track", TRACK)
    add(rig, "q", "bob", "还在测试。" + "操作记录" * 300 + "最后还是超时，怎么办？")
    assert due(rig, {"issues": [OPEN]})["state"] == "committed"
    material = json.loads(rig.model.calls[-1]["messages"][0]["content"])
    assert material["new"][0][-1].endswith("怎么办？")
    assert deliver(rig).text.endswith("怎么办？")
    add(rig, "answer", "bob", "重新登录后确认已解决")
    due(rig, {"issues": [{"source": 1, "evidence": 2, "status": "resolved"}]})
    second = json.loads(rig.model.calls[-1]["messages"][0]["content"])
    assert second["pending"][0][-1].endswith("怎么办？")
    assert "已解决" in deliver(rig).text


def test_next_scan_recovers_a_late_live_message_once_but_never_reopens_old_history(rig):
    rig.app.grant(ROOM, ALICE, CAPS)
    rig.app.manage(ROOM, ALICE, "track", TRACK)
    assert due(rig)["state"] == "silent"
    previous = rig.now[0]
    rig.app.backfill(ROOM, [Message("old", "bob", "离线旧问题", previous - 1000)])
    add(rig, "stale", "bob", "过期补投", 600_000)
    add(rig, "same", ROOM.account, "微信自己的文本", 1000)
    add(rig, "q", "bob", "两秒前的进度呢？", 2000)
    add(rig, "edge", "chris", "刚好跨过截止", 0)
    assert due(rig, {"issues": [OPEN]})["state"] == "committed"
    evidence = json.loads(rig.model.calls[-1]["messages"][0]["content"])["new"]
    assert [r[-1] for r in evidence] == ["两秒前的进度呢？", "刚好跨过截止"]
    assert "两秒前" in deliver(rig).text
    rig.app = rig.reopen()
    assert due(rig)["state"] == "silent" and len(rig.model.calls) == 1


def test_daily_tracking_does_not_go_before_the_first_requested_midnight(rig):
    rig.app.grant(ROOM, ALICE, CAPS)
    args = dict(TRACK, trigger={"kind": "daily", "hour": 0})
    rig.app.manage(ROOM, ALICE, "start_at_midnight", args)
    assert due(rig)["state"] == "silent"
    add(rig, "q", "bob", "超出用户最初的日期", 2000)
    assert due(rig)["state"] == "silent" and not rig.model.calls
