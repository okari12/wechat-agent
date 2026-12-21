"""Calendar reminders use the same permission and delivery path as one-off reminders."""
from datetime import datetime, timedelta, timezone

import pytest
from test_feature_boundaries import ROOM, SCOPE, ask, grant, member_call, ungrant
from test_session_hooks import make as make  # noqa: PLC0414 - exported fixture
from test_session_hooks import message

from wechat_agent.core.scheduler import fire_due_reminders
from wechat_agent.tools.schedule_tools import parse_reminder_spec
from wechat_agent.types import LLMResponse, ToolCall

CN = timezone(timedelta(hours=8))


def local(value):
    return datetime.fromisoformat(value).replace(tzinfo=CN)


@pytest.mark.parametrize("raw,base,target,repeat,content", [
    ("每个月4号提醒发月报", "2026-12-17", "2027-01-04 09:00", "monthly:4", "发月报"),
    ("每月四日提醒我发月报", "2026-12-04 08:59", "2026-12-04 09:00", "monthly:4", "发月报"),
    ("每个月 4 号 下午三点半 提醒大家交表", "2026-12-04 09:00", "2026-12-04 15:30", "monthly:4", "交表"),
    ("每月04日 09:00 发月报", "2026-12-04 09:00", "2027-01-04 09:00", "monthly:4", "发月报"),
    ("每月31号 20:30 对账", "2027-02-01", "2027-03-31 20:30", "monthly:31", "对账"),
    ("每月最后一天提醒我结账", "2028-02-02", "2028-02-29 09:00", "monthly:last", "结账"),
    ("每周一 上午9点半 周会", "2026-12-14 10:00", "2026-12-21 09:30", "weekly", "周会"),
    ("每星期天提醒我休息", "2026-12-19", "2026-12-20 09:00", "weekly", "休息"),
    ("每天晚上八点提醒我打卡", "2026-12-19", "2026-12-19 20:00", "daily", "打卡"),
    ("30分钟后提醒我喝水", "2026-12-19", "2026-12-19 00:30", "", "喝水"),
])
def test_calendar(raw, base, target, repeat, content):
    assert parse_reminder_spec(raw, now_dt=local(base)) == (local(target).timestamp(), repeat, content)


@pytest.mark.parametrize("raw", [
    "每个月0号提醒发月报", "每月32日 开会", "每周八 12:00 吃饭", "每月4号提醒我",
    "每个月4号 25:00 开会", "每月4号 9:67 开会", "每个月4号早上 开会", "每月4号下午三点",
    "每月4号12:30", "每月4号 09:00", "每月4号",
    "0分钟后 提醒喝水", "9" * 5000 + "分钟后 喝水",
])
def test_invalid_cannot_turn_into_a_default_time_with_the_bad_time_in_the_body(raw):
    assert parse_reminder_spec(raw) is None


def test_natural_monthly_tool_and_group_lifecycle(make):
    rt = make()
    rt.set_group_enabled(ROOM, True)
    args = {"action": "add", "when": "每个月4号", "content": "发月报"}
    phrase = "每个月4号提醒发月报"
    denied = member_call(rt, "reminder", args, prompt=phrase, key="no")
    assert denied.tool_traces[0].error == "repeat_forbidden"
    grant(rt, "repeat_reminder")
    rt.provider.chat.side_effect = [
        LLMResponse(tool_calls=(ToolCall("a", "reminder", args),
                                ToolCall("b", "reminder", {**args, "when": "每月4日 09:00"}))),
        LLMResponse(content="已记好。"),
    ]
    result = ask(rt, "make", phrase)
    assert all(r.ok and "每月4号" in r.result_summary and "09:00" in r.result_summary for r in result.tool_traces)
    listing = member_call(rt, "reminder", {"action": "list"}, key="list", prompt="查看我的定时任务")
    assert "每月4号" in listing.tool_traces[0].result_summary
    with rt.db.read() as c:
        rows = c.execute("SELECT * FROM reminders").fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert row["scope_id"] == SCOPE and row["content"] == "发月报"
    assert row["repeat_spec"] == "monthly:4"
    due = row["trigger_at"]
    ungrant(rt)
    assert not fire_due_reminders(rt.db, now=due)
    grant(rt, "repeat_reminder")
    assert len(fire_due_reminders(rt.db, now=due)) == 1
    assert not fire_due_reminders(rt.db, now=due)
    cancelled = member_call(rt, "reminder", {"action": "delete", "reminder_id": 1}, key="cancel", prompt="取消一号提醒")
    assert "已取消" in cancelled.tool_traces[0].result_summary
    assert not fire_due_reminders(rt.db, now=due + 366 * 86400)


@pytest.mark.parametrize("when,first,after,next_date", [
    ("每月31日", "2027-01-31", "2027-01-31", "2027-03-31"),
    ("每月4号", "2026-12-04", "2028-02-29", "2028-03-04"),
    ("每月最后一天", "2028-01-31", "2028-01-31", "2028-02-29"),
    ("每周一", "2026-12-14", "2026-12-22", "2026-12-28"),
])
def test_missed_runs_send_once_and_keep_calendar_time(make, when, first, after, next_date):
    rt = make()
    args = {"action": "add", "when": f"{when} 15:30", "content": "检查"}
    rt.provider.chat.side_effect = [
        LLMResponse(tool_calls=(ToolCall("plan", "reminder", args),)), LLMResponse(content="好"),
    ]
    result = rt.handle_event(message("create", f"{when} 15:30提醒我检查"))
    assert result.tool_traces[0].ok
    with rt.db.transaction() as c:
        c.execute("UPDATE reminders SET trigger_at=?", (local(first + " 15:30").timestamp(),))
    now = local(after + " 16:00").timestamp()
    ids = fire_due_reminders(rt.db, now=now)
    assert len(ids) == 1 and not fire_due_reminders(rt.db, now=now)
    with rt.db.read() as c:
        assert c.execute("SELECT trigger_at FROM reminders").fetchone()[0] == local(next_date + " 15:30").timestamp()
        cmd = c.execute("SELECT * FROM outbound_commands WHERE command_id=?", (ids[0],)).fetchone()
        assert cmd["conversation_id"] == "alice" and "检查" in cmd["text"]


@pytest.mark.parametrize("when,content,ok", [
    ("每个月4号", "9:30要开会", True),
    ("每个月4号 每周一", "发报告", False),
    ("每周二 上午", "开会", False),
])
def test_model_fields_are_separate(make, when, content, ok):
    rt = make()
    rt.set_group_enabled(ROOM, True)
    grant(rt, "repeat_reminder")
    result = member_call(rt, "reminder", {"action": "add", "when": when, "content": content})
    assert result.tool_traces[0].ok is ok
    with rt.db.read() as c:
        row = c.execute("SELECT * FROM reminders").fetchone()
    if ok:
        assert row["content"] == content and datetime.fromtimestamp(row["trigger_at"], CN).hour == 9
        assert datetime.fromtimestamp(row["trigger_at"], CN).minute == 0
    else:
        assert row is None
