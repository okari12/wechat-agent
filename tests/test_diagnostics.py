"""End-to-end checks use synthetic messages and inspect only the diagnostics copy."""
import json
import re
import sqlite3
import threading
import time
from dataclasses import replace

import pytest

from test_session_hooks import make, message
from wechat_agent.types import LLMResponse, ToolCall

SCOPE = "group:g@chatroom"
VERSION = "aa" * 20
ADAPTER = "12" * 8
TEXT = "今天下午的会议改到三点了。记得提前十分钟到会议室准备材料！另外把上周的进度报告也带上。"


def install(rt, **kwargs):
    from wechat_agent.observability import enable, TraceReader
    state = rt.config.data_dir / "deploy_state"
    state.mkdir(exist_ok=True)
    (state / "deployed_sha").write_text(VERSION)
    rt.set_group_enabled("g@chatroom", True)
    stream = enable(rt, **kwargs)
    rt.sync_heartbeat(startup=False, adapter={"adapterVersion": ADAPTER})
    return stream, TraceReader(rt.config, rt.db)


def confirm(rt, cmd, ok=True):
    assert rt.begin_outbound(cmd["id"], cmd["attemptId"], "desktop")
    assert rt.ack_outbound(cmd["id"], ok=ok, error="" if ok else "private-error:private-token",
                           attempt_id=cmd["attemptId"], instance_id="desktop")


def test_split_delivery_waits_for_all_receipts_and_reconciles_after_restart(make):
    rt = make()
    stream, reader = install(rt)
    rt.provider.chat.return_value = LLMResponse(content=TEXT)
    evt = message("room:private-event", "private-message", group=True)
    assert len(rt.handle_event(evt).outbound_ids) == 3
    assert rt.handle_event(evt).duplicate
    assert stream.flush()
    entries = reader.recent(SCOPE)
    assert len(entries) == 1
    first = entries[0]
    key = first["id"]
    assert re.fullmatch("[a-f0-9]{32}", key)
    assert first["version"] == VERSION[:12] and first["adapter"] == ADAPTER
    assert first["status"] == "queued" and first["duplicates"] == 1
    assert reader.detail("dm:alice", key) is None
    confirm(rt, rt.poll_next_outbound(0, instance_id="desktop"))
    assert stream.flush()
    row = reader.detail(SCOPE, key)
    assert row["status"] == "partial" and row["confirmed"] == 1 and len(row["commands"]) == 3
    assert {"ingress", "turn_commit", "enqueue", "lease", "begin", "receipt"} <= {
        e["stage"] for e in row["spans"]}
    assert len({s["command"] for s in row["spans"] if s["stage"] == "enqueue"}) == 3
    stream.close()
    for _ in range(2):
        confirm(rt, rt.poll_next_outbound(0, instance_id="desktop"))
    row = reader.detail(SCOPE, key)
    assert row["status"] == "sent" and row["confirmed"] == 3 and row["elapsed_ms"] >= 0
    assert row["incomplete"]
    with sqlite3.connect(stream.path) as c:
        dump = "\n".join(c.iterdump())
    for value in ("private-event", "private-name", "alice", "private-message", "private-token", TEXT, SCOPE):
        assert value not in dump + json.dumps(row, ensure_ascii=False)


def test_command_skip_exceptions_and_rollbacks(make):
    rt = make()
    stream, reader = install(rt)
    try:
        rt.handle_event(message("a", "/帮助", group=True))
        rt.handle_event(message("b", "/帮助", group=True))
        rt.provider.chat.side_effect = ValueError("private-raw")
        with pytest.raises(ValueError):
            rt.handle_event(message("c", "private-data"))
        with pytest.raises(RuntimeError):
            with rt.db.transaction():
                rt.handle_event(message("rolled", "/帮助"))
                raise RuntimeError("roll back")
        rt.set_group_enabled("g@chatroom", False)
        rt.handle_event(message("disabled", group=True))
        assert stream.flush()
        assert len(reader.recent(SCOPE)) == 2
        cmd = reader.detail(SCOPE, reader.recent(SCOPE)[0]["id"])
        assert any(s["stage"] == "command_commit" for s in cmd["spans"])
        rows = reader.recent("dm:alice")
        assert len(rows) == 1 and rows[0]["status"] == "failed"
        assert "private-raw" not in json.dumps(rows)
        assert stream.stats()["excluded"] == 1
    finally:
        stream.close()


def test_async_link_progress_and_cross_target_alerts_are_separate(make, monkeypatch):
    rt = make()
    rt.config = replace(rt.config, auto_url_async=True)
    stream, reader = install(rt)
    ready, proceed = threading.Event(), threading.Event()
    def parse(**kwargs):
        ready.set()
        assert proceed.wait(3)
        rt.notify_admin("private-status")
        return "test", (), {"url": "https://example.org/demo", "text": "private-link"}

    monkeypatch.setattr("wechat_agent.core.session.build_auto_url_reply", parse)
    with rt.db.transaction() as c:
        c.execute("INSERT OR REPLACE INTO group_settings(scope_id,conversation_id,auto_url_summary,updated_at) "
                  "VALUES(?,?,1,1)", (SCOPE, "g@chatroom"))
    try:
        out = rt.handle_event(message("a", "https://example.org/demo", group=True))
        assert out.reason == "auto_url_async_dispatched" and ready.wait(1)
        assert stream.flush()
        assert reader.recent(SCOPE)[0]["status"] == "running"
    finally:
        proceed.set()
    assert rt.wait_for_inflight(2)
    assert stream.flush()
    entry = reader.recent(SCOPE)[0]
    row = reader.detail(SCOPE, entry["id"])
    assert row["status"] == "queued" and len(row["commands"]) == 1
    assert any(s["stage"] == "link" for s in row["spans"])
    assert not reader.recent("dm:alice")
    stream.close()


def test_dropped_or_unavailable_trace_store_does_not_block_business(make, monkeypatch):
    rt = make()
    stream, reader = install(rt, capacity=1)
    busy = threading.Event()
    release = threading.Event()
    original = stream._write
    def blocked(*a, **kw):
        busy.set()
        release.wait(5)
        return original(*a, **kw)
    monkeypatch.setattr(stream, "_write", blocked)
    try:
        rt.handle_event(message("first"))
        assert busy.wait(1)
        assert rt.handle_event(message("second")).outbound_ids
        assert rt.wait_for_inflight(0) and stream.stats()["dropped"] > 0
        assert rt.poll_next_outbound(0) and rt.poll_next_outbound(0)
    finally:
        release.set()
        stream.close()
    assert reader.recent("dm:alice")[0]["incomplete"]


def test_reader_handles_missing_db_and_untrusted_fields(make, monkeypatch):
    from wechat_agent.observability import point
    rt = make()
    stream, reader = install(rt)
    def provider(**kw):
        point("javascript:secret", name="private-payload")
        point("tool", name="private-payload", reason="https://example.org/private")
        return LLMResponse(content="ok")
    rt.provider.chat.side_effect = provider
    rt.handle_event(message("abc"))
    stream.close()
    key = reader.recent("dm:alice")[0]["id"]
    result = reader.detail("dm:alice", key)
    assert "private" not in str(result) and "secret" not in str(result)
    stream.path.unlink()
    assert reader.detail("dm:alice", key)["incomplete"]
    assert not stream.path.exists()


def test_attempts_do_not_inflate_logical_turns_or_escape_telemetry(make):
    import httpx
    from wechat_agent.providers.base import retry_connection

    class Provider:
        count = 0

        @retry_connection
        def chat(self, **kwargs):
            self.count += 1
            if self.count == 1:
                raise httpx.ConnectTimeout("private-timeout")
            if self.count == 2:
                return LLMResponse(content="", tool_calls=(
                    ToolCall("private-id", "memory", {"action": "list", "q": "private-args"}),
                    ToolCall("private-id-2", "private-hook", {"key": "private-args"})))
            return LLMResponse(content="完成")

    rt = make()
    stream, reader = install(rt)
    rt.provider.chat.side_effect = Provider().chat
    assert rt.handle_event(message("model")).outbound_ids
    stream.close()
    key = reader.recent("dm:alice")[0]["id"]
    row = reader.detail("dm:alice", key)
    assert "private" not in str(row)
    def get(name):
        return [s for s in row["spans"] if s["stage"] == name]
    assert len(get("context")) == 1 and len(get("policy")) >= 1
    assert [s["count"] for s in get("model")] == [1, 2]
    assert [(s["status"], s["count"]) for s in get("request")] == [("failed", 1), ("ok", 2), ("ok", 1)]
    assert get("request")[0]["reason"] == "timeout"
    assert [s["parent"] for s in get("request")] == [s["span"] for s in get("model") for _ in range(3-s["count"])]
    assert len(get("retry")) == 1 and get("retry")[0]["duration"] > 0
    assert [(s["name"], s["status"]) for s in get("tool")] == [("memory", "ok"), ("unknown", "rejected")]


def test_lost_receipt_late_confirmation_and_attempts(make):
    rt = make()
    stream, reader = install(rt)
    rt.handle_event(message("retry", group=True))
    first = rt.poll_next_outbound(0, instance_id="desktop")
    confirm(rt, first, ok=False)
    second = rt.poll_next_outbound(0, instance_id="desktop")
    assert rt.begin_outbound(second["id"], second["attemptId"], "desktop")
    with rt.db.transaction() as c:
        c.execute("UPDATE outbound_commands SET lease_until=0")
    assert not rt.poll_next_outbound(0, instance_id="desktop")
    assert stream.flush()
    key = reader.recent(SCOPE)[0]["id"]
    row = reader.detail(SCOPE, key)
    assert row["status"] == "uncertain" and not row["incomplete"]
    assert len({s["attempt"] for s in row["spans"] if s["stage"] == "lease"}) == 2
    assert rt.ack_outbound(second["id"], ok=True, attempt_id=second["attemptId"], instance_id="desktop")
    stream.close()
    row = reader.detail(SCOPE, key)
    assert row["status"] == "sent" and any(s["reason"] == "late_ack" for s in row["spans"])
    assert "private" not in str(row) and first["id"] not in str(row)


def test_failure_open_when_sqlite_is_unavailable_and_recovers(make):
    rt = make()
    stream, reader = install(rt)
    stream.path.mkdir()
    try:
        assert rt.handle_event(message("first")).outbound_ids
        assert stream.flush() and stream.stats()["errors"]
        assert reader.recent("dm:alice")[0]["status"] == "queued"
        stream.path.rmdir()
        rt.handle_event(message("second"))
        assert stream.flush() and stream.stats()["written"]
        assert not reader.recent("dm:alice")[0]["incomplete"]
    finally:
        stream.close()


def test_coalesced_request_links_to_one_leader(make):
    from concurrent.futures import ThreadPoolExecutor
    rt = make()
    stream, reader = install(rt)
    started, release = threading.Event(), threading.Event()

    def provider(**kw):
        started.set()
        assert release.wait(4)
        return LLMResponse(content="已处理")

    rt.provider.chat.side_effect = provider
    with ThreadPoolExecutor(max_workers=2) as workers:
        lead = workers.submit(rt.handle_event, message("first", "总结一下", group=True))
        assert started.wait(1)
        follow = workers.submit(rt.handle_event, message("second", "总结呢", group=True))
        try:
            assert rt.coalescer.wait_for_inflight_waiter(scope_id=SCOPE, sender_id="alice", timeout_s=1)
        finally:
            release.set()
        assert lead.result().outbound_ids and not follow.result().outbound_ids
    stream.close()
    child, leader = reader.recent(SCOPE)
    assert child["leader"] == leader["id"] and child["status"] == "skipped"
    assert not child["commands"] and len(leader["commands"]) == 1


def test_video_diagnostics_include_limit_and_omit_urls_and_filenames(make, monkeypatch):
    from wechat_agent.tools import web
    rt = make()
    stream, reader = install(rt)
    monkeypatch.setattr(web, "_probe_video_meta", lambda *_: (90, 1, 1, "mp4"))
    monkeypatch.setattr(web, "_extract_video_keyframes_grid", lambda *a, **kw: None)
    monkeypatch.setattr(web, "_download_video_to_file", lambda *a, **kw: (None, "download_timeout"))
    def provider(**kw):
        path = rt.config.data_dir / "private.mp4"
        path.write_bytes(b"video")
        web._prepare_video_for_delivery(path, rt.config.data_dir, max_duration_s=30)
        web._share_video("https://example.org/private", rt.config.data_dir)
        web.lookup_cached_url_record("https://example.org/private")
        return LLMResponse(content="video")
    rt.provider.chat.side_effect = provider
    rt.handle_event(message("video"))
    stream.close()
    row = reader.detail("dm:alice", reader.recent("dm:alice")[0]["id"])
    assert "private" not in str(row)
    assert {"too_long", "download_timeout", "miss"} <= {s["reason"] for s in row["spans"]}


def test_voice_delivery_fallback_preserves_specific_reason(make, monkeypatch):
    from test_voice_session import wav, voice_call
    from wechat_agent.providers.dashscope_voice import DashScopeVoice
    rt = make()
    rt.config = rt.speech.config = rt.agent_loop._config = replace(
        rt.config, dashscope_api_key="dummy", voice_output=True, voice_input=True)
    stream, reader = install(rt)
    rt.provider.chat.return_value = voice_call()
    monkeypatch.setattr(DashScopeVoice, "synthesize", lambda *a, **kw: wav(16))
    rt.handle_event(message("tts", "给我发语音"))
    cmd = rt.poll_next_outbound(0, instance_id="desktop")
    assert cmd["kind"] == "text"
    confirm(rt, cmd)
    stream.close()
    row = reader.detail("dm:alice", reader.recent("dm:alice")[0]["id"])
    assert row["status"] == "sent"
    assert any(s["name"] == "send_voice" and s["status"] == "ok" for s in row["spans"])
    assert any(s["name"] == "tts" and s["reason"] == "voice_too_long" for s in row["spans"])


def test_invalid_ids_and_version_cannot_bypass_allowlist(make):
    from wechat_agent.observability import point
    rt = make()
    stream, reader = install(rt)
    rt.sync_heartbeat(startup=False, adapter={"adapterVersion": "private-device"})
    (rt.config.data_dir / "deploy_state" / "deployed_sha").write_text("private-path")
    def provider(**kw):
        point("tool", name="memory", span_id="private-span")
        return LLMResponse(content="完成")
    rt.provider.chat.side_effect = provider
    rt.handle_event(message("help", "/帮助"))
    rt.handle_event(message("one"))
    stream.close()
    with sqlite3.connect(stream.path) as conn:
        assert "private" not in "\n".join(conn.iterdump())
    cmd = reader.detail("dm:alice", reader.recent("dm:alice")[1]["id"])
    assert any(s["stage"] == "command_commit" and s["name"] == "help" for s in cmd["spans"])


def test_switch_and_disabled_path_do_not_create_a_sidecar(tmp_path, monkeypatch):
    from wechat_agent.config import AgentConfig
    from wechat_agent.gateway.http_server import build_runtime

    monkeypatch.setenv("AGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_TRACE_ENABLED", "0")
    rt = build_runtime(AgentConfig.from_env(tmp_path / "missing"))
    try:
        assert rt.telemetry is None
        assert rt.handle_event(message("a", "/帮助")).outbound_ids
        assert not (tmp_path / "traces.sqlite3").exists()
    finally:
        rt.drain()
        rt.db.close()


def test_rollback_events_do_not_create_timeline(make):
    rt = make()
    stream, reader = install(rt)
    with pytest.raises(ValueError):
        with rt.db.transaction():
            rt.handle_event(message("rollback", "/帮助"))
            raise ValueError("rollback")
    stream.close()
    assert not reader.recent("dm:alice")
    assert stream.stats()["written"] == 0
