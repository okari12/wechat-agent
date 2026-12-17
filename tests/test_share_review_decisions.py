"""Synthetic replays of automatic, direct and conversational share checks."""
from __future__ import annotations

import json
import sqlite3
import time
from unittest.mock import Mock

import pytest

from test_diagnostics import SCOPE, install
from test_link_review import ALLOW, DENY, TOPICS, UNKNOWN
from test_share_reader import ctx
from wechat_agent.config import AgentConfig
from wechat_agent.core.decisions import InvalidDecision
from wechat_agent.core.planner import parse_planner_decision
from wechat_agent.core.session import SessionRuntime
from wechat_agent.core.share_review import REASONS, ReviewDecision
from wechat_agent.core.tools import ToolRegistry
from wechat_agent.storage.db import Database
from wechat_agent.tools import share_policy, web
from wechat_agent.tools.all import register_all_tools
from wechat_agent.types import InboundEvent, LLMResponse, ToolCall

URL = "https://example.org/private-link"
ROOM = "g@chatroom"


def test_planner_can_read_wrapped_decisions_without_accepting_duplicate_keys():
    assert parse_planner_decision('回答\n' + '{"action":"reply","hint":"简单回答"}').action == "reply"
    assert parse_planner_decision('{"action":"skip","action":"reply"}').action == "skip"
    assert parse_planner_decision('{"action":"reply"}{"action":"skip"}').action == "skip"


@pytest.mark.parametrize("raw", [
    ALLOW + DENY, "before " + ALLOW, "ALLOW", "SKIP", "{}", "[]", "null",
    ALLOW.replace('"action"', '"action":"skip","action"'),
    DENY.replace('skip', 'allow'), DENY.replace('"text"', '"image"'), DENY.replace('"text"', '"video_frame"'),
    DENY.replace('political_event', 'explicit_act'), DENY.replace('political_event', 'private-material'),
    DENY.replace('"text"', '["text"]'), DENY[:-1] + ',"excerpt":"private-material"}',
    '[' * 1500 + ALLOW + ']' * 1500,
])
def test_untrusted_verdict_is_retryable_and_never_grants_access(ctx, monkeypatch, raw):
    ctx.config.link_review_topics = TOPICS
    fetch = web_page(monkeypatch)
    ctx.provider.chat.return_value = LLMResponse(content=raw)
    for _ in range(2):
        result = web._h_read_url(ctx, {"url": URL})
        assert result.terminal and result.display_text == share_policy.UNVERIFIED
        assert not result.outbound_media
    assert fetch.call_count == ctx.provider.chat.call_count == 2
    with ctx.db.read() as c:
        assert not c.execute("SELECT 1 FROM kv_state WHERE key LIKE 'blocked_urls:%'").fetchone()


def test_categories_match_actions_topics_and_available_visuals():
    for category, reasons in REASONS.items():
        action = {"safe": "allow", "unknown": "unknown"}.get(category, "skip")
        for reason in reasons:
            source = "video_frame" if action == "skip" else "unknown"
            raw = json.dumps(dict(action=action, reason=reason, category=category, source=source))
            verdict = ReviewDecision.parse(raw, topics="中国政治、博彩", visuals=("image", "video_frame"))
            assert (verdict.action, verdict.category, verdict.reason) == (action, category, reason)
    with pytest.raises(InvalidDecision):
        ReviewDecision.parse(DENY, topics="博彩", visuals=())
    with pytest.raises(InvalidDecision):
        ReviewDecision.parse(DENY.replace("political_event", "configured_topic").replace(
            "cn_politics", "excluded_topic"), topics=TOPICS, visuals=())


@pytest.fixture
def server(tmp_path):
    web.clear_url_result_cache()
    cfg = AgentConfig(data_dir=tmp_path, group_cooldown_s=0, burst_quiet_s=0, group_prompt_dedup_window_s=0,
                      proactive_cooldown_s=0, link_review_topics=TOPICS, auto_url_async=False)
    tools = ToolRegistry()
    register_all_tools(tools, config=cfg)
    provider, planner = Mock(), Mock()
    planner.chat.return_value = LLMResponse(content='{"action":"reply","reason":"follow-up"}')
    rt = SessionRuntime(config=cfg, db=Database(cfg.db_path), provider=provider, registry=tools,
                        planner_provider=planner)
    stream, reader = install(rt)
    try:
        yield rt, stream, reader
    finally:
        rt.drain(3)
        stream.close()
        rt.db.close()
        web.clear_url_result_cache()


def web_page(monkeypatch, body="private-material"):
    fetch = Mock(return_value=dict(title="文档", url=URL, content=body, image_urls=[]))
    monkeypatch.setattr(web, "fetch_url_text", fetch)
    return fetch


def incoming(key, text, *, mention=True, account="test-account"):
    return InboundEvent(key, ROOM, True, "alice", "private-sender", text, mentioned=mention, account_id=account)


def call(url=None):
    return LLMResponse(content="", tool_calls=(ToolCall("t1", "read_url", {"url": url} if url else {}),))


def recent(stream, reader):
    assert stream.flush()
    return reader.recent(SCOPE)


def test_link_then_two_question_marks_get_one_receipt_and_private_trace(server, monkeypatch):
    rt, stream, reader = server
    fetch = web_page(monkeypatch)
    rt.provider.chat.side_effect = [call(URL), LLMResponse(content=DENY), call(), call()]
    first = rt.handle_event(incoming("a", "请看一下 " + URL))
    assert first.reply_text == share_policy.SKIP and len(first.outbound_ids) == 1
    for key in ("b", "c"):
        followup = rt.handle_event(incoming(key, "？", mention=False))
        assert not followup.outbound_ids and followup.reason == "outbound_deduped"
    rows = recent(stream, reader)
    assert fetch.call_count == 1 and rt.provider.chat.call_count == 4
    assert rt.planner_provider.chat.call_count == 2
    assert [r["flow"] for r in rows] == ["planner_agent", "planner_agent", "direct_agent"]
    assert [r["review"]["stage"] for r in rows] == ["review_cache", "review_cache", "review_model"]
    assert all(r["review"]["category"] == "cn_politics" for r in rows)
    assert all(r["review"]["reason"] == "political_event" for r in rows)
    assert sum(len(row["commands"]) for row in rows) == 1
    with rt.db.read() as c:
        cache = c.execute("SELECT value FROM kv_state WHERE key=?", ("blocked_urls:" + SCOPE,)).fetchone()[0]
        assert c.execute("SELECT count(*) FROM outbound_commands").fetchone()[0] == 1
    with sqlite3.connect(stream.path) as history:
        dump = "\n".join(history.iterdump())
    for item in ("private-link", "private-material", "private-sender", "test-account", URL, SCOPE):
        assert item not in cache + dump + json.dumps(rows)


def test_notice_dedupe_respects_target_account_and_delivery(server, monkeypatch):
    rt, stream, reader = server
    web_page(monkeypatch)
    other = URL + "2"
    rt.provider.chat.side_effect = [call(URL), LLMResponse(content=DENY), call(other), LLMResponse(content=DENY)]
    first = rt.handle_event(incoming("a", "看看 " + URL))
    second = rt.handle_event(incoming("b", "另一个 " + other))
    assert first.outbound_ids and second.outbound_ids
    assert rt.handle_event(incoming("c", "重试 " + URL)).reason == "outbound_deduped"
    assert rt.handle_event(incoming("d", "重试 " + URL, account="another")).outbound_ids
    with rt.db.transaction() as c:
        c.execute("UPDATE outbound_commands SET status='failed' WHERE command_id=?", first.outbound_ids)
    assert rt.handle_event(incoming("e", "重新看 " + URL)).outbound_ids
    with rt.db.transaction() as c:
        c.execute("UPDATE normalized_messages SET source_time=? WHERE is_bot=1", (time.time()-60,))
    assert rt.handle_event(incoming("f", "再看 " + URL)).outbound_ids
    assert rt.provider.chat.call_count == 4


@pytest.mark.parametrize("body,category", [
    ("中国政治新闻", "cn_politics"), ("未成年人性感写真", "minor_safety"),
    ("性交易", "sexual_services"), ("成人内容", "explicit_sexual"),
])
def test_rule_and_cached_rule_are_visible_on_auto_and_command_paths(server, monkeypatch, body, category):
    rt, stream, reader = server
    fetch = web_page(monkeypatch, body)
    with rt.db.transaction() as c:
        c.execute("INSERT OR REPLACE INTO group_settings(scope_id,conversation_id,auto_url_summary,updated_at)"
                  " VALUES(?,?,1,1)", (SCOPE, ROOM))
    auto = rt.handle_event(incoming("a", URL, mention=False))
    assert auto.reason == "auto_url_filtered" and not auto.outbound_ids
    explicit = rt.handle_event(incoming("b", "/摘要 " + URL))
    assert explicit.reply_text == share_policy.SKIP
    rows = recent(stream, reader)
    assert [r["flow"] for r in rows] == ["direct_command", "automatic_link"]
    assert [r["review"]["stage"] for r in rows] == ["review_cache", "review_rule"]
    assert all(r["review"]["category"] == category for r in rows)
    assert fetch.call_count == 1
    rt.provider.chat.assert_not_called()


@pytest.mark.parametrize("raw,code", [
    (UNKNOWN, "insufficient_evidence"), ("SKIP", "review_invalid"), (TimeoutError(), "timeout"),
    (RuntimeError("private-error"), "review_unavailable"),
])
def test_only_a_confirmed_block_can_be_cached(server, monkeypatch, raw, code):
    rt, stream, reader = server
    fetch = web_page(monkeypatch)
    rt.provider.chat.side_effect = [raw if isinstance(raw, Exception) else LLMResponse(content=raw),
                                    LLMResponse(content=ALLOW), LLMResponse(content="网页概述")]
    first = rt.handle_event(incoming("a", "/摘要 " + URL))
    assert first.reply_text == share_policy.UNVERIFIED
    second = rt.handle_event(incoming("b", "/摘要 " + URL))
    assert second.reply_text.endswith("网页概述")
    accepted, failed = recent(stream, reader)
    assert accepted["review"]["status"] == "ok" and accepted["review"]["category"] == "safe"
    assert failed["review"]["reason"] == code and failed["review"]["status"] == "uncertain"
    assert fetch.call_count == 2 and rt.provider.chat.call_count == 3
