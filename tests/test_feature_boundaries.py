"""A visible tool list is a snapshot, never permission to execute a tool."""
import json
import time
from dataclasses import replace
from unittest.mock import Mock

import pytest
from test_session_hooks import make as make  # noqa: PLC0414 - exported fixture
from test_session_hooks import message

from wechat_agent.core.scheduler import fire_due_reminders
from wechat_agent.types import LLMResponse, ToolCall

ROOM = "g@chatroom"
SCOPE = "group:" + ROOM


def ask(rt, key, prompt, who="bob", room=ROOM):
    event = message(key, prompt, group=True, user=who)
    return rt.handle_event(replace(event, conversation_id=room))


def member_call(rt, name, args, *, prompt="请处理", key="natural", before=None, who="bob", room=ROOM):
    replies = iter([LLMResponse(tool_calls=(ToolCall(key, name, args),)), LLMResponse(content="好")])

    def respond(**kwargs):
        response = next(replies)
        if before and response.tool_calls:
            before()
        return response

    rt.provider.chat.side_effect = respond
    return ask(rt, key, prompt, who=who, room=room)


def reminder_call(rt, key, when, content, **options):
    args = {"action": "add", "when": when, "content": content}
    return member_call(rt, "reminder", args, prompt=f"{when}提醒我{content}", key=key, **options).tool_traces[0]


def disabled(rt, *features):
    with rt.db.transaction() as c:
        c.execute("INSERT INTO group_settings(scope_id,conversation_id,disabled_tools_json,updated_at)"
                  "VALUES(?,?,?,0) ON CONFLICT(scope_id) DO UPDATE SET disabled_tools_json=excluded.disabled_tools_json",
                  (SCOPE, ROOM, json.dumps(features)))


def count(rt, table="reminders"):
    with rt.db.read() as c:
        return c.execute(f"SELECT count(*) FROM {table} WHERE scope_id=?", (SCOPE,)).fetchone()[0]


def grant(rt, capability):
    with rt.db.transaction() as c:
        c.execute("INSERT INTO member_grants VALUES(?,?,?,?,0)", (SCOPE, "bob", capability, "alice"))


def ungrant(rt):
    with rt.db.transaction() as c:
        c.execute("DELETE FROM member_grants")


@pytest.mark.parametrize("feature,expected", [("", 8), ("web_search", 7)])
def test_one_disabled_query_per_ordinary_turn(make, feature, expected):
    rt = make()
    rt.set_group_enabled(ROOM, True)
    if feature:
        disabled(rt, feature)
    statements = []
    with rt.db.read() as c:
        c.set_trace_callback(statements.append)
    assert ask(rt, "base", "今天星期几").outbound_ids
    with rt.db.read() as c:
        c.set_trace_callback(None)
    tools = rt.provider.chat.call_args.kwargs["tools"]
    assert len(tools) == expected
    assert sum("disabled_tools_json" in sql for sql in statements) == 1


@pytest.mark.parametrize("legacy", ["reminder", "add_reminder"])
def test_reminders_use_the_model_and_existing_items_remain_manageable(make, legacy):
    rt = make()
    rt.set_group_enabled(ROOM, True)
    rt.set_group_enabled("b@chatroom", True)
    menu = ask(rt, "help", "/帮助").reply_text
    assert not rt.provider.chat.called
    for cmd in ("/提醒", "/remind", "/提醒列表", "/reminders", "/删提醒", "/delremind"):
        assert rt.registry.match_command(cmd + " 5分钟后 喝水") is None and cmd not in menu
    assert reminder_call(rt, "old", "5分钟后", "开会").ok
    disabled(rt, legacy)
    assert reminder_call(rt, "other", "5分钟后", "喝水", room="b@chatroom").ok
    result = member_call(rt, "reminder", {"action": "add", "when": "5分钟后", "content": "喝水"})
    trace = result.tool_traces[0]
    assert not trace.executed and "已关闭" in trace.deny_reason
    tools = {s["function"]["name"]: s["function"] for s in rt.provider.chat.call_args.kwargs["tools"]}
    assert tools["reminder"]["parameters"]["properties"]["action"]["enum"] == ["list", "delete"]
    assert count(rt) == 1
    assert member_call(rt, "reminder", {"action": "list"}, key="show", prompt="我有哪些提醒").tool_traces[0].ok
    refused = member_call(rt, "reminder", {"action": "delete", "reminder_id": 1}, key="no",
                          prompt="取消一号", who="charlie").tool_traces[0]
    assert not refused.ok and "只能取消" in refused.result_summary
    assert member_call(rt, "reminder", {"action": "delete", "reminder_id": 1}, key="del",
                       prompt="请取消我创建的编号1的提醒").tool_traces[0].ok
    assert reminder_call(rt, "yes", "3分钟后", "喝水", who="alice").ok
    grant(rt, "tool:reminder")
    assert reminder_call(rt, "granted", "1小时后", "出门").ok


@pytest.mark.parametrize("alias", ["/摘要", "/tldr", "/总结卡片"])
def test_read_aliases_cannot_reopen_disabled_reader(make, alias, monkeypatch):
    rt = make()
    rt.set_group_enabled(ROOM, True)
    disabled(rt, "read_url")
    handler = Mock(side_effect=AssertionError("a disabled reader ran"))
    registry = rt.registry
    spec = registry.match_command(alias)[0]
    monkeypatch.setitem(registry._by_cmd, alias, replace(spec, handler=handler))
    result = ask(rt, "read", alias + " https://example.org/a")
    assert "已关闭" in result.reply_text and not rt.provider.chat.called


def test_revalidate_model_calls_after_waiting(make):
    rt = make()
    rt.set_group_enabled(ROOM, True)
    grant(rt, "repeat_reminder")
    result = member_call(rt, "reminder", {"action": "add", "when": "每天 09:00", "content": "开会"},
                         before=lambda: ungrant(rt))
    assert not result.tool_traces[0].ok and not count(rt)
    result = member_call(rt, "reminder", {"action": "add", "when": "30分钟后", "content": "开会"},
                         key="off", prompt="新建提醒", before=lambda: rt.set_group_enabled(ROOM, False))
    assert not count(rt) and not result.outbound_ids
    assert not rt.is_group_enabled(ROOM)


def test_tool_call_retains_neither_revoked_exception_nor_old_switch(make):
    rt = make()
    rt.set_group_enabled(ROOM, True)
    disabled(rt, "reminder")
    grant(rt, "tool:reminder")
    result = member_call(rt, "reminder", {"action": "add", "when": "3分钟后", "content": "喝水"},
                         before=lambda: ungrant(rt))
    assert not result.tool_traces[0].executed and count(rt) == 0


def test_memory_writes_follow_switch_and_read_and_forget_keep_their_own_permissions(make):
    rt = make()
    rt.set_group_enabled(ROOM, True)
    grant(rt, "manage_memory")
    assert "已" in ask(rt, "mem", "/记群 爱好散步").reply_text
    disabled(rt, "memory")
    assert "已关闭" in ask(rt, "off", "/记群 爱好远足").reply_text
    result = member_call(rt, "memory", {"action": "save_group", "content": "爱好远足"})
    assert not result.tool_traces[0].executed
    assert member_call(rt, "memory", {"action": "list"}, key="ml", prompt="查看记忆").tool_traces[0].ok
    assert count(rt, "memory_items") == 1
    assert "已删除" in ask(rt, "del", "/删记忆 1").reply_text
    assert count(rt, "memory_items") == 0


def test_duplicate_model_call_and_group_disabled_before_due(make):
    rt = make()
    rt.set_group_enabled(ROOM, True)
    rt.provider.chat.side_effect = [LLMResponse(tool_calls=tuple(
        ToolCall(n, "reminder", {"action": "add", "when": "5分钟后", "content": "集合"})
        for n in ("first", "second"))), LLMResponse(content="好的")]
    result = ask(rt, "once", "五分钟后提醒集合")
    assert count(rt) == 1 and all(t.ok for t in result.tool_traces)
    assert ask(rt, "once", "五分钟后提醒集合").duplicate
    rt.set_group_enabled(ROOM, False)
    assert not fire_due_reminders(rt.db, now=time.time() + 400)
    with rt.db.read() as c:
        assert c.execute("SELECT count(*) FROM outbound_commands WHERE command_id LIKE 'remind-%'").fetchone()[0] == 0


def test_due_group_reminder_pauses_while_group_is_disabled_and_resumes_once(make):
    rt = make()
    rt.set_group_enabled(ROOM, True)
    assert reminder_call(rt, "one", "3分钟后", "喝水").ok
    due = time.time() + 600
    rt.set_group_enabled(ROOM, False)
    assert not fire_due_reminders(rt.db, now=due)
    rt.set_group_enabled(ROOM, True)
    assert len(fire_due_reminders(rt.db, now=due)) == 1
    assert not fire_due_reminders(rt.db, now=due)


def test_repeating_reminders_require_current_grant_at_delivery(make):
    rt = make()
    rt.set_group_enabled(ROOM, True)
    grant(rt, "repeat_reminder")
    assert reminder_call(rt, "daily", "每天 09:00", "集合").ok
    ungrant(rt)
    with rt.db.transaction() as c:
        c.execute("UPDATE reminders SET trigger_at=100")
    rt.scheduler.tick_once()
    with rt.db.read() as c:
        assert not c.execute("SELECT 1 FROM outbound_commands WHERE command_id LIKE 'remind-%'").fetchone()


def test_disabled_read_url_does_not_remove_search_or_cross_groups(make):
    rt = make()
    rt.set_group_enabled(ROOM, True)
    rt.set_group_enabled("b@chatroom", True)
    disabled(rt, "url_summary")
    ask(rt, "one", "普通消息")
    names = {f["function"]["name"] for f in rt.provider.chat.call_args.kwargs["tools"]}
    assert "web_search" in names and "read_url" not in names
    ask(rt, "two", "普通消息", room="b@chatroom")
    assert "read_url" in {f["function"]["name"] for f in rt.provider.chat.call_args.kwargs["tools"]}
