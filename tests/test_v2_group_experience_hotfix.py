"""Regression tests for live group experience hotfixes:
1. Unmentioned long prompt + URL must not be hijacked into auto_url_summary.
2. X mobile tracking param (`?a=...&s=19`) must produce a shared cache_key so read_url reuses auto_url cache.
3. X login wall (`X - 包罗万象的应用` / `SEE WHAT'S HAPPENING` / `/i/flow/login`) must be caught as access wall.
4. FxTwitter embedded `article` blocks (on tweet or quote) and `/i/article/<id>` URLs are extracted cleanly.
5. Evaluation boundary & anti-defamation rules live in CORE_POLICY, hot_memory, and search_history.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import wechat_agent.tools.web as web_mod
from wechat_agent.config import AgentConfig
from wechat_agent.core.heartflow import HeartflowConfig, HeartflowEngine
from wechat_agent.core.preprocess import ParsedInbound
from wechat_agent.core.routing import route_message
from wechat_agent.core.tools import ToolContext, ToolRegistry
from wechat_agent.memory.context import CORE_POLICY
from wechat_agent.memory.service import ScopedMemory
from wechat_agent.storage.db import Database
from wechat_agent.tools.core_primitives import _h_search_history
from wechat_agent.tools.share_source import Target
from wechat_agent.types import Actor, InboundEvent, Scope


def test_route_does_not_hijack_prompt_with_url_into_auto_url() -> None:
    engine = HeartflowEngine(HeartflowConfig(mode="soft", in_dialog_window_s=120.0))
    scope_id = "group:g1@chatroom"
    # Simulate bot just replied to this user in active dialog.
    engine.note_direct(scope_id)
    engine.mark_reply(scope_id, proactive=False)

    prompt_with_url = (
        "假设文章中的预测在未来几年里逐步成为现实。根据你对我的了解，我目前正在投入时间的技能中，"
        "哪些可能迅速贬值？未来三年应该加倍投入哪些技能？\n"
        "https://x.com/i/article/2124634870681063424"
    )
    ev = InboundEvent(
        event_id="ev-prompt-url",
        conversation_id="g1@chatroom",
        is_group=True,
        sender_id="u1",
        sender_name="MemberA",
        text=prompt_with_url,
        mentioned=False,
    )
    route = route_message(
        engine,
        scope_id,
        ev,
        ParsedInbound(msg_type="text", content=prompt_with_url),
        prompt_with_url,
        mentioned=False,
        quote_bot=False,
        command=False,
        has_reference=False,
        stale=False,
        has_media=False,
        settings=lambda: {"auto_url_summary": 1, "proactive_enabled": 1, "chime_enabled": 1, "free_reply": 0},
        terms=lambda: ("助手",),
        fold=lambda: False,
    )
    assert route.auto_url is None
    assert route.trigger == "active_dialog"

    # Short question with URL also stays in conversational routing, not auto_url.
    short_q = "分析一下这个 https://example.com/post"
    ev_q = InboundEvent("ev-q", "g1@chatroom", True, "u1", "MemberA", short_q, False)
    route_q = route_message(
        engine,
        scope_id,
        ev_q,
        ParsedInbound(msg_type="text", content=short_q),
        short_q,
        mentioned=False,
        quote_bot=False,
        command=False,
        has_reference=False,
        stale=False,
        has_media=False,
        settings=lambda: {"auto_url_summary": 1, "proactive_enabled": 1, "chime_enabled": 1, "free_reply": 0},
        terms=lambda: ("助手",),
        fold=lambda: False,
    )
    assert route_q.auto_url is None

    # Bare URL (or brief non-directive share) still routes to auto_url_summary.
    bare = "https://x.com/example/status/2133218340524982645?a=GPSnnbumV-r8EygpaBE&s=19"
    ev_bare = InboundEvent("ev-bare", "g1@chatroom", True, "u2", "MemberB", bare, False)
    route_bare = route_message(
        engine,
        scope_id,
        ev_bare,
        ParsedInbound(msg_type="text", content=bare),
        bare,
        mentioned=False,
        quote_bot=False,
        command=False,
        has_reference=False,
        stale=False,
        has_media=False,
        settings=lambda: {"auto_url_summary": 1, "proactive_enabled": 1, "chime_enabled": 1, "free_reply": 0},
        terms=lambda: ("助手",),
        fold=lambda: False,
    )
    assert route_bare.auto_url == bare


def test_x_mobile_share_tracking_param_a_enables_shared_cache_key() -> None:
    t1 = Target.parse("https://x.com/alice/status/2133218340524982645?a=GPSnnbumV-r8EygpaBE&s=19")
    t2 = Target.parse("https://x.com/alice/status/2133218340524982645")
    assert t1 is not None and t2 is not None
    assert t1.identity == "x:2133218340524982645"
    assert t1.cache_key == "x:2133218340524982645"
    assert t1.cache_key == t2.cache_key

    art = Target.parse("https://x.com/i/article/2124634870681063424")
    assert art is not None
    assert art.identity == "x_article:2124634870681063424"
    assert art.cache_key == "x_article:2124634870681063424"


def test_x_login_wall_detected_as_access_wall() -> None:
    assert web_mod._looks_like_access_wall(
        "X - 包罗万象的应用",
        "X - 包罗万象的应用 SEE WHAT’S HAPPENING 登录",
        "https://x.com/i/article/2124634870681063424",
    )
    assert web_mod._looks_like_access_wall(
        "Log in to X / X",
        "Don't miss what's happening. People on X are the first to know.",
        "https://x.com/i/flow/login?redirect_after_login=%2Fi%2Farticle%2F123",
    )
    # A real article discussing X login walls on another domain must not be misclassified.
    assert not web_mod._looks_like_access_wall(
        "How web scrapers handle login walls",
        "This engineering essay explains how modern sites such as X display a login wall to anonymous visitors. " * 12,
        "https://example.org/blog/login-walls",
    )


def test_parse_twitter_rich_extracts_embedded_article_and_i_article_url(
    tmp_path: Path, monkeypatch: Any
) -> None:
    fx_payload = {
        "tweet": {
            "text": "强烈推荐大家读一下这篇文章",
            "likes": 120,
            "retweets": 15,
            "replies": 8,
            "author": {"name": "TechWriter", "screen_name": "techwriter"},
            "quote": {
                "text": "",
                "author": {"name": "AI Lead", "screen_name": "ailead"},
                "article": {
                    "title": "AI Engineering in 2029",
                    "content": {
                        "blocks": [
                            {"text": "First prediction about verification."},
                            {"text": "Second prediction about architecture."},
                        ]
                    },
                },
            },
        }
    }

    seen_urls: list[str] = []

    def fake_fetch(url: str, **kwargs: Any) -> tuple[str, str, bytes]:
        seen_urls.append(url)
        return url, "application/json", json.dumps(fx_payload).encode("utf-8")

    monkeypatch.setattr(web_mod, "_fetch_with_per_hop_ssrf_guard", fake_fetch)

    res = web_mod.parse_twitter_rich(
        "https://x.com/i/article/2124634870681063424",
        tmp_path,
    )
    assert res is not None
    text, media, rec = res
    assert seen_urls == ["https://api.fxtwitter.com/i/status/2124634870681063424"]
    assert "AI Engineering in 2029" in text
    assert "First prediction about verification." in text
    assert rec["platform"] == "x"
    assert media == ()


def test_epistemic_boundary_in_core_policy_and_search_history(tmp_path: Path) -> None:
    assert "评价边界" in CORE_POLICY
    assert "不要粉饰" in CORE_POLICY
    assert "严禁据此贬低" in CORE_POLICY
    assert "自贬话术" in CORE_POLICY

    db = Database(tmp_path / "agent.db")
    scope = Scope("group", "group:g1@chatroom", "g1@chatroom", display_name="测试群")
    actor = Actor("user", "u1", "MemberA")
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO scopes (scope_id, scope_type, conversation_id, display_name, persona, enabled, context_version, updated_at) "
            "VALUES (?, 'group', 'g1@chatroom', '测试群', 'klee', 1, 1, 1000.0)",
            (scope.scope_id,),
        )
        conn.execute(
            "INSERT INTO normalized_messages (event_id, scope_id, account_id, sender_id, sender_name, is_bot, msg_type, content, source_time, created_at) "
            "VALUES ('ev1', ?, '', 'u1', 'MemberA', 0, 'text', '聊了一下代理配置', 1700000000.0, 1700000000.0)",
            (scope.scope_id,),
        )
    ctx = ToolContext(
        scope=scope,
        actor=actor,
        memory=ScopedMemory(db, scope),
        db=db,
        registry=ToolRegistry(),
        source="llm",
        config=AgentConfig(data_dir=tmp_path),
    )
    res = _h_search_history(ctx, {"query": "代理", "hours": 0})
    assert res.ok
    assert "不含成员真实工作与产出" in res.llm_summary
    db.close()
