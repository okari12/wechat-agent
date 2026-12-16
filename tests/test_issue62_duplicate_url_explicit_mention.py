"""Issue #62: explicit @bot resend of a deduped link must not be silently skipped."""
from __future__ import annotations
import json
import time
from pathlib import Path
from typing import Any
from wechat_agent.config import AgentConfig
from wechat_agent.core.session import SessionRuntime
from wechat_agent.core.tools import ToolRegistry
from wechat_agent.storage.db import Database
from wechat_agent.tools.all import register_all_tools
from wechat_agent.types import InboundEvent, LLMResponse, OutboundItem

BOT_NICK = "测试助手"
GROUP_A = "synth62a" + "@chatroom"
GROUP_B = "synth62b" + "@chatroom"
DM_USER = "u_synth_dm_62"
URL = "https://example.org/issue62-article"
REPLY = "正常对话可见回复"


class _Provider:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def chat(self, **kwargs: Any) -> LLMResponse:
        self.calls.append(kwargs)
        return LLMResponse(content=REPLY)


def _make_runtime(tmp_path: Path, monkeypatch: Any) -> tuple[SessionRuntime, _Provider, list[str], AgentConfig]:
    import wechat_agent.core.session as session_mod
    personas = tmp_path / "personas"
    personas.mkdir()
    (personas / "assistant.md").write_text("---\nname: 助手\n---\n你是助手。", encoding="utf-8")
    cfg = AgentConfig(
        data_dir=tmp_path / "data", personas_dir=personas, admin_user_id="u_synth_admin_62",
        auto_url_async=False, auto_url_dedup_window_s=1800.0, group_cooldown_s=0.0,
        group_hourly_cap=0, burst_quiet_s=0.0, burst_max_wait_s=1.0,
        empty_mention_quiet_s=0.0,
        group_prompt_dedup_window_s=0.0, proactive_cooldown_s=0.0,
    )
    db = Database(cfg.db_path)
    provider = _Provider()
    reg = ToolRegistry()
    register_all_tools(reg, config=cfg)
    rt = SessionRuntime(config=cfg, db=db, provider=provider, registry=reg)
    rt.sync_heartbeat(startup=False, self_nick=BOT_NICK)
    parser_calls: list[str] = []

    def fake_build(**kwargs: Any) -> tuple[str, tuple[Any, ...], dict[str, Any]]:
        parser_calls.append(str(kwargs["url"]))
        text = "📕 自动解析摘要"
        return text, (), {"platform": "web", "url": URL, "text": text, "image_paths": []}
    monkeypatch.setattr(session_mod, "build_auto_url_reply", fake_build)
    for conv, name in ((GROUP_A, "群A"), (GROUP_B, "群B")):
        rt.set_group_enabled(conv, True, display_name=name)
        with db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO group_settings (scope_id, conversation_id, auto_url_summary, updated_at) "
                "VALUES (?, ?, 1, 1.0)", (f"group:{conv}", conv),
            )
    return rt, provider, parser_calls, cfg


def _event(event_id: str, text: str, *, mentioned: bool = False, group: str = GROUP_A) -> InboundEvent:
    return InboundEvent(
        event_id=event_id, conversation_id=group, is_group=True,
        sender_id="u_synth_sender_62", sender_name="Alice", text=text,
        mentioned=mentioned, timestamp=time.time(),
    )


def _task_error(rt: SessionRuntime, event_id: str) -> tuple[str, str]:
    with rt.db.read() as conn:
        row = conn.execute("SELECT status, error FROM inbox_tasks WHERE event_id = ?", (event_id,)).fetchone()
    assert row is not None
    return str(row["status"]), str(row["error"] or "")


def test_duplicate_url_explicit_mention_gets_visible_reply_without_reparse(tmp_path: Path, monkeypatch: Any) -> None:
    rt, provider, parser_calls, cfg = _make_runtime(tmp_path, monkeypatch)
    try:
        # 1. First share: automatic preview parse and one visible outbound.
        first = rt.handle_event(_event("ev62-first", URL))
        assert first.reason == "auto_url_summary" and len(first.outbound_ids) == 1
        assert len(parser_calls) == 1
        # 2. Ordinary duplicate: still silently deduplicated (no outbound, no parser call).
        ordinary = rt.handle_event(_event("ev62-ordinary", URL))
        assert ordinary.reason == "auto_url_duplicate_skipped" and ordinary.outbound_ids == ()
        assert _task_error(rt, "ev62-ordinary") == ("done", "auto_url_duplicate_skipped")
        assert len(parser_calls) == 1
        # 3. Duplicate with explicit @bot: must NOT be silently skipped.
        explicit = rt.handle_event(_event("ev62-explicit", f"@{BOT_NICK} {URL}", mentioned=True))
        assert explicit.reason == "auto_url_duplicate_replied" and len(explicit.outbound_ids) == 1
        assert "解析过" in explicit.reply_text and not provider.calls
        assert len(parser_calls) == 1  # no re-download/reparse
        assert _task_error(rt, "ev62-explicit") == ("done", "auto_url_duplicate_replied")
        # 4. Explicit @bot with follow-up question text: normal conversation, never URL dedup.
        followup = rt.handle_event(
            _event("ev62-followup", f"@{BOT_NICK} 这个链接主要讲了什么？ {URL}", mentioned=True)
        )
        assert followup.reason == "agent_replied" and len(followup.outbound_ids) == 1
        assert followup.reply_text == REPLY and len(provider.calls) == 1
        assert len(parser_calls) == 1 and _task_error(rt, "ev62-followup")[1] != "auto_url_duplicate_skipped"
        # 5. Once the dedup window expires, the same link auto-parses again.
        old = time.time() - cfg.auto_url_dedup_window_s - 10.0
        key = f"auto_url_seen:group:{GROUP_A}"
        with rt.db.transaction() as conn:
            row = conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
            seen = json.loads(str(row["value"]))
            conn.execute(
                "UPDATE kv_state SET value = ?, updated_at = ? WHERE key = ?",
                (json.dumps({k: old for k in seen}), old, key),
            )
        with rt._rate_lock:
            for scope_key in list(rt._recent_scope_urls):
                if scope_key[0] == f"group:{GROUP_A}":
                    rt._recent_scope_urls[scope_key] = old
        refreshed = rt.handle_event(_event("ev62-expired", URL))
        assert refreshed.reason == "auto_url_summary" and len(refreshed.outbound_ids) == 1
        assert len(parser_calls) == 2
    finally:
        rt.db.close()


def test_repeated_mentions_with_default_output_and_group_cooldown(tmp_path, monkeypatch):
    from dataclasses import replace
    rt, provider, parsers, config = _make_runtime(tmp_path, monkeypatch)
    rt.config = replace(config, group_cooldown_s=6)
    try:
        rt.handle_event(_event("first", URL))
        with rt.db.read() as c:
            before = c.execute("SELECT value FROM kv_state WHERE key LIKE 'auto_url_seen:%'").fetchone()[0]
        for i in range(2):
            result = rt.handle_event(_event(f"again-{i}", f"@{BOT_NICK} {URL}", mentioned=True))
            assert len(result.outbound_ids) == 1 and "解析过" in result.reply_text
        with rt.db.read() as c:
            assert c.execute("SELECT value FROM kv_state WHERE key LIKE 'auto_url_seen:%'").fetchone()[0] == before
            assert not c.execute("SELECT 1 FROM outbound_commands WHERE kind!='text'").fetchone()
        assert not provider.calls and len(parsers) == 1
    finally:
        rt.db.close()


def test_in_progress_and_new_short_link_to_already_seen_target(tmp_path, monkeypatch):
    from dataclasses import replace
    import threading

    rt, provider, _, config = _make_runtime(tmp_path, monkeypatch)
    rt.config = replace(config, auto_url_async=True)
    entered, proceed = threading.Event(), threading.Event()

    def waiting(**kwargs):
        entered.set()
        assert proceed.wait(3)
        items = ()
        if kwargs["url"] != URL:
            (kwargs["media_dir"] / "redundant.mp4").write_bytes(b"test")
            items = (OutboundItem(kind="video", media_url="/test", media_file="redundant.mp4"),)
        return "内容", items, {"url": URL, "text": "内容", "image_paths": []}

    monkeypatch.setattr("wechat_agent.core.session.build_auto_url_reply", waiting)
    try:
        rt.handle_event(_event("first", URL))
        assert entered.wait(1)
        result = rt.handle_event(_event("ask", f"@{BOT_NICK} {URL}", mentioned=True))
        assert "解析中" in result.reply_text and len(result.outbound_ids) == 1 and not provider.calls
    finally:
        proceed.set()
    assert rt.wait_for_inflight(2)
    rt.config = config
    other = "https://example.org/different-shortlink"
    result = rt.handle_event(_event("alias", f"@{BOT_NICK} {other}", mentioned=True))
    assert "解析过" in result.reply_text and len(result.outbound_ids) == 1 and not provider.calls
    assert not (rt.config.media_dir / "redundant.mp4").exists()
    with rt.db.read() as conn:
        seen = json.loads(conn.execute("SELECT value FROM kv_state WHERE key LIKE 'auto_url_seen:%'").fetchone()[0])
        assert seen[URL] == seen[other]
        assert not conn.execute("SELECT 1 FROM outbound_commands WHERE kind!='text'").fetchone()
    assert rt.drain(1)
    rt.db.close()


def test_url_dedup_state_does_not_leak_across_groups_or_dm(tmp_path: Path, monkeypatch: Any) -> None:
    rt, _, parser_calls, _ = _make_runtime(tmp_path, monkeypatch)
    try:
        assert rt.handle_event(_event("ev62-a1", URL)).reason == "auto_url_summary"
        assert rt.handle_event(_event("ev62-a2", URL)).reason == "auto_url_duplicate_skipped"
        # Same URL in another group must auto-parse independently.
        other_group = rt.handle_event(_event("ev62-b1", URL, group=GROUP_B))
        assert other_group.reason == "auto_url_summary" and len(other_group.outbound_ids) == 1
        assert len(parser_calls) == 2
        # DM must neither be suppressed by nor pollute the group's link dedup state.
        dm = rt.handle_event(InboundEvent(
            event_id="ev62-dm", conversation_id=DM_USER, is_group=False,
            sender_id=DM_USER, sender_name="Bob", text=f"@{BOT_NICK} {URL}",
            mentioned=True, timestamp=time.time(),
        ))
        assert dm.reason == "agent_replied" and len(dm.outbound_ids) == 1
        assert len(parser_calls) == 2
        with rt.db.read() as conn:
            keys = [r["key"] for r in conn.execute("SELECT key FROM kv_state").fetchall()]
        assert f"auto_url_seen:group:{GROUP_A}" in keys
        assert f"auto_url_seen:group:{GROUP_B}" in keys
        assert f"auto_url_seen:dm:{DM_USER}" not in keys
    finally:
        rt.db.close()
