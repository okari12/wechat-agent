"""History tools return a bounded slice and aggregate in SQLite, scoped before merging."""
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from wechat_agent.storage.db import Database
from wechat_agent.tools import builtin, core_primitives

NOW = 1773336600  # 2026-03-13 01:30 UTC+8


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    db = Database(tmp_path / "db")
    monkeypatch.setattr(time, "time", lambda: NOW)
    yield SimpleNamespace(db=db, scope=SimpleNamespace(scope_id="group:a", scope_type="group"),
                          event_id="", raw_args="", memory=Mock())
    db.close()


def say(ctx, eid, text, offset=-1, *, user="a", name="Alice", group="group:a", acct="a",
        bot=0, silver=True, legacy=True):
    with ctx.db.transaction() as c:
        if silver:
            c.execute("INSERT INTO normalized_messages (scope_id,event_id,account_id,sender_id,sender_name,"
                      "content,is_bot,source_time,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                      (group, eid, acct, user, name, text, bot, NOW + offset, NOW))
        if legacy:
            c.execute("INSERT INTO group_messages (scope_id,event_id,sender_id,sender_name,content,is_bot,created_at)"
                      " VALUES (?,?,?,?,?,?,?)", (group, eid, user, name, text, bot, NOW + offset))


def test_fence_and_account_scope_apply_to_rows_and_statistics(ctx):
    say(ctx, "same", "正确", -5)
    say(ctx, "other", "其他账号", -4, acct="b")
    say(ctx, "cross", "其他群", -3, group="group:b")
    say(ctx, "cmd", "/帮助", -2)
    say(ctx, "ask", "提问", -1)
    say(ctx, "new", "之后收到的补录", -6)
    ctx.event_id = "ask"
    result = core_primitives._h_search_history(ctx, {})
    assert result.data["total_matched"] == 2
    assert "Alice(1)" in result.display_text and "正确" in result.display_text
    assert not any(w in result.display_text for w in ("其他账号", "其他群", "提问", "补录"))


def test_consistent_period_and_compatibility_rows(ctx):
    say(ctx, "day", "昨天", -19 * 3600)
    say(ctx, "today", "早", -1)
    say(ctx, "legacy", "老版本", -2, silver=False)
    say(ctx, "raw", "新版本", -3, legacy=False)
    say(ctx, "bot", "助手", -4, bot=1)
    say(ctx, "future", "未来", 2)
    result = core_primitives._h_search_history(ctx, {"period": "today"})
    assert result.data["total_matched"] == 4 and "昨天" not in result.display_text
    assert "Alice(3)" in result.display_text and "未来" not in result.display_text
    assert builtin._h_group_stats(ctx, {}).data["ranking"] == [{"name": "Alice", "count": 3}]


def test_resolved_account_does_not_match_similar_nicknames(ctx):
    say(ctx, "a", "本人旧名", name="A")
    say(ctx, "b", "其他人", user="b", name="Alice B")
    ctx.memory.resolve_member.return_value = (("a", "Alice"), [])
    result = core_primitives._h_search_history(ctx, {"sender_name": "Alice"})
    assert "本人旧名" in result.display_text and "其他人" not in result.display_text


def test_search_is_literal_and_secondary_copy_cannot_override_silver(ctx):
    say(ctx, "a", "精确匹配 10%")
    say(ctx, "b", "精确匹配 100")
    say(ctx, "c", "过期记录 10%", silver=False)
    say(ctx, "c", "更正消息", legacy=False)
    result = core_primitives._h_search_history(ctx, {"query": "10%"})
    assert result.data["total_matched"] == 1 and "过期记录" not in result.display_text


def test_newest_records_are_ordered_deterministically_and_total_is_exact(ctx):
    for i in range(25):
        say(ctx, str(i), f"消息{i:02d}")
    result = core_primitives._h_search_history(ctx, {"limit": 2})
    assert result.data["total_matched"] == 25 and result.data["count"] == 2
    assert result.display_text.index("消息23") < result.display_text.index("消息24")


def test_single_huge_media_caption_cannot_bypass_history_budget(ctx):
    say(ctx, "a", "图片")
    with ctx.db.transaction() as c:
        c.execute("UPDATE normalized_messages SET media_id='m',media_summary=?", ("图" * 50000,))
    result = core_primitives._h_search_history(ctx, {})
    assert len(result.display_text) <= core_primitives.MAX_HISTORY_CHARS
    assert "图片 #m" in result.display_text


def test_ambiguous_member_is_not_merged(ctx):
    say(ctx, "a", "本人旧名")
    ctx.memory.resolve_member.return_value = (None, [("a", "Alice"), ("b", "Alice")])
    result = core_primitives._h_search_history(ctx, {"sender_name": "Alice"})
    assert not result.ok and result.error == "ambiguous"
    assert "本人旧名" not in result.display_text
