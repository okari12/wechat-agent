"""The same scoped, UTC+8 conversation feeds ranking, summaries, word clouds and quotes."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import time
from unittest.mock import Mock

import pytest

from wechat_agent.config import AgentConfig
from wechat_agent.storage.db import Database
from wechat_agent.tools import analytics, builtin, quotes
from wechat_agent.types import LLMResponse

CN = timezone(timedelta(hours=8))
NOW = datetime(2025, 10, 12, 1, 30, tzinfo=CN).timestamp()


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    cfg = AgentConfig(data_dir=tmp_path)
    db = Database(cfg.db_path)
    mock = Mock()
    mock.chat.return_value = LLMResponse(content="总结")
    monkeypatch.setattr(time, "time", lambda: NOW)
    context = SimpleNamespace(db=db, scope=SimpleNamespace(scope_id="group:a", scope_type="group",
                              display_name="测试群", conversation_id="a"), provider=mock, config=cfg,
                              event_id="request", raw_args="", actor=SimpleNamespace(user_id="a", display_name="甲"))
    yield context
    db.close()


def say(ctx, eid, text, offset, *, user="a", name="甲", group="group:a", bot=0):
    with ctx.db.transaction() as c:
        c.execute("INSERT INTO group_messages (scope_id,event_id,sender_id,sender_name,content,is_bot,created_at)"
                  " VALUES (?,?,?,?,?,?,?)", (group, eid, user, name, text, bot, NOW + offset))


@pytest.mark.parametrize("period,expected", [("今日", 2), ("本周", 3), ("7天", 3), ("7d", 3)])
def test_group_outputs_share_period_and_sender_rules(ctx, monkeypatch, tmp_path, period, expected):
    say(ctx, "late", "昨天", -5401)
    say(ctx, "midnight", "零点", -5400, name="老名字")
    say(ctx, "other", "不在本群", -3, group="group:b")
    say(ctx, "today", "今天", -2, name="A")
    say(ctx, "bot", "机器人", -1, bot=1)
    say(ctx, "cmd", "   /帮助", -1)
    say(ctx, "blank", "  ", -1)
    say(ctx, "future", "超前", 2)
    render = Mock(return_value=(tmp_path / "cloud.png", [("零点", 1)]))
    monkeypatch.setattr(analytics, "render_wordcloud_png", render)
    result = builtin._h_group_stats(ctx, {"period": period})
    assert result.data["ranking"] == [{"name": "A", "count": expected}]
    assert analytics._h_wordcloud(ctx, {"period": period}).ok
    inputs = render.call_args.args[0]
    assert inputs == (["昨天", "零点", "今天"] if expected == 3 else ["零点", "今天"])
    assert analytics._h_summary(ctx, {"period": period}).ok
    prompt = ctx.provider.chat.call_args.kwargs["messages"][0]["content"]
    assert "00:00" in prompt and "今天" in prompt
    assert ("昨天" in prompt) == (expected == 3)
    assert not any(w in prompt for w in ("机器人", "超前", "不在本群", "/帮助"))
    assert "不可信" in ctx.provider.chat.call_args.kwargs["instructions"]


def test_zero_arg_quote_cannot_capture_later_arrivals_or_its_own_command(ctx):
    say(ctx, "old", "选我", -4)
    say(ctx, "bot", "机器人", -3, bot=1)
    say(ctx, "command", "  /状态", -2)
    say(ctx, "request", "收录金句", -1)
    say(ctx, "late", "下一条", 0)
    assert quotes._h_save_quote(ctx, {}).data["content"] == "选我"


def test_profile_ignores_future_messages_and_admin_commands(ctx):
    say(ctx, "now", "想法", -2)
    say(ctx, "command", "  /设置", -1)
    say(ctx, "no", "其他人", -1, user="other")
    say(ctx, "late", "下一条", 1)
    result = analytics._h_profile(ctx, {})
    assert not result.ok and result.error == "too_few"
    ctx.provider.chat.assert_not_called()


def test_legacy_stats_retains_all_ties_deterministically(ctx):
    say(ctx, "y", "前", -1, user="y", name="Y")
    say(ctx, "a", "后", -1, user="a", name="A")
    result = builtin._h_group_stats(ctx, {"period": "week"})
    assert result.data["ranking"] == [{"name": "A", "count": 1}, {"name": "Y", "count": 1}]
    assert builtin._h_fortune(ctx, {}).data["date"] == "2025-10-12"


@pytest.mark.parametrize("ref,account,ok", [
    ("first", "a", True), ("first", "b", False), ("missing", "a", False), ("", "a", False),
])
def test_save_quote_uses_exact_scoped_reference(ctx, ref, account, ok):
    say(ctx, "first", "引用的内容", -4)
    say(ctx, "second", "最新消息", -3)
    say(ctx, "request", "/录金句", -2)
    with ctx.db.transaction() as c:
        for eid, acct, target in [("first", account, ""), ("second", "a", ""), ("request", "a", ref)]:
            c.execute("INSERT INTO normalized_messages (scope_id,event_id,account_id,sender_id,sender_name,"
                      "msg_type,refer_event_id,source_time,created_at) VALUES ('group:a',?,?, 'a','甲',?,?,1,1)",
                      (eid, acct, "quote" if eid == "request" else "text", target))
    result = quotes._h_save_quote(ctx, {})
    assert result.ok == ok
    if ok:
        assert result.data["content"] == "引用的内容"
    else:
        with ctx.db.read() as c:
            assert not c.execute("SELECT 1 FROM group_quotes").fetchone()


def test_quote_author_must_be_resolved_before_attribution(ctx):
    ctx.memory = Mock()
    ctx.memory.resolve_member.return_value = (None, [("first", "甲"), ("second", "甲")])
    result = quotes._h_save_quote(ctx, {"content": "示例", "author": "甲"})
    assert not result.ok and result.error == "ambiguous"
    with ctx.db.read() as c:
        assert not c.execute("SELECT 1 FROM group_quotes").fetchone()
