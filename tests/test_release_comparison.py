"""Offline, end-to-end release comparison using only synthetic groups and charges."""
from dataclasses import replace
import json
import sqlite3
import time

import httpx
import pytest

from test_session_hooks import make, message
from test_diagnostics import confirm, install, SCOPE, TEXT, VERSION, ADAPTER
from wechat_agent.types import LLMResponse


def usage(rt, event_id, status, nano, scope=SCOPE):
    with rt.db.transaction() as conn:
        conn.execute("INSERT INTO api_usage(started,day,scope_id,persona,event_id,kind,model,nano,status) "
                     "VALUES(?,?,?,?,?,?,?,?,?)",
                     (time.time(), "2000-01-01", scope, "secret-role", event_id, "chat", "private-model", nano, status))


def test_release_facts_include_pending_and_partial_without_inflating_success(make):
    rt = make()
    stream, reader = install(rt)
    try:
        rt.provider.chat.return_value = LLMResponse(content=TEXT)
        result = rt.handle_event(message("private-id", group=True))
        assert len(result.outbound_ids) == 3
        confirm(rt, rt.poll_next_outbound(0, instance_id="desktop"))
        usage(rt, "private-id", "reported", 120)
        usage(rt, "private-id", "estimated", 80)
        usage(rt, "private-id", "unpriced", 0)
        usage(rt, "private-id", "uncertain", 9000)
        usage(rt, "private-id", "reported", 8888, "group:other@chatroom")
        assert stream.flush()
        summary = reader.compare(SCOPE)
        assert summary["observed"] == summary["total"] == 1 and not summary["truncated"]
        version, = summary["versions"]
        assert version["version"] == VERSION[:12] and version["adapters"] == {ADAPTER: 1}
        assert version["responses"] == 1 and version["confirmed"] == 0
        assert version["partial"] == 1 and version["pending"] == 1 and version["failed"] == 0
        assert version["oldest_pending_s"] >= 0
        assert version["latency"]["count"] == 0 and version["confirmation_rate"] is None
        assert version["fees"] == dict(reported_nano=120, estimated_nano=80, unpriced=1, unknown=1,
                                       rejected=0, rows=4, reported_per_confirmed_nano=None)
        assert "private" not in str(summary) and "secret-role" not in str(summary)
        for _ in range(2):
            confirm(rt, rt.poll_next_outbound(0, instance_id="desktop"))
        assert stream.flush()
        version, = reader.compare(SCOPE)["versions"]
        assert version["confirmed"] == 1 and version["commands"] == 3
        assert version["latency"] == {"count": 1, "p50_ms": None, "p95_ms": None}
        assert version["partial"] == version["pending"] == version["failed"] == version["incomplete"] == 0
        assert version["oldest_pending_s"] is None and version["fees"]["reported_nano"] == 120
        assert reader.compare("dm:absent")["versions"] == []
    finally:
        stream.close()


def test_release_cli_never_discloses_chat_or_creates_a_database(tmp_path, make, capsys):
    from scripts.compare_releases import main

    absent = tmp_path / "missing"
    with pytest.raises(SystemExit):
        main(["--data-dir", str(absent), "--enabled-groups"])
    assert not absent.exists()
    rt = make()
    stream, _ = install(rt)
    rt.handle_event(message("private-id", group=True))
    rt.handle_event(message("private-dm"))
    stream.close()
    result = main(["--data-dir", str(rt.config.data_dir), "--enabled-groups", "--hours", "2"])
    assert result == 0
    text = capsys.readouterr().out
    assert "private" not in text and SCOPE not in text and "alice" not in text
    report, = json.loads(text)
    assert report["versions"][0]["pending"] == report["total"] == 1


def test_proactive_and_unpriced_traffic_never_claims_paid_response_success(make):
    from wechat_agent.observability.comparison import _Release

    release = _Release()
    for idx in range(25):
        row = dict(started=float(idx), spans=[], status="sent", leader="", elapsed_ms=4, incomplete=False,
                   commands=[dict(status="sent", attempts=1, video=False)], duplicates=0, reason="agent_replied")
        dims = dict(route="proactive" if idx % 5 == 0 else "conversation",
                    model="unknown", policy="unknown", kind="text", adapter="unknown")
        release.add(row, dims, [{"status": "unpriced", "nano": 0}])
    status = release.finish("local", 60)
    assert status["proactive"] == status["proactive_confirmed"] == 5
    assert status["confirmed"] == status["responses"] == 20
    assert status["confirmation_rate"] == 1
    assert status["fees"]["reported_per_confirmed_nano"] is None


def test_report_stays_read_only_across_active_transaction_and_counts_failed_requests(make):
    from concurrent.futures import ThreadPoolExecutor

    rt = make()
    stream, reader = install(rt)
    rt.provider.chat.side_effect = httpx.ReadTimeout("private timeout")
    try:
        with pytest.raises(httpx.ReadTimeout):
            rt.handle_event(message("slow", group=True))
        assert stream.flush()
        with ThreadPoolExecutor(max_workers=1) as pool, rt.db.transaction() as conn:
            conn.execute("UPDATE inbound_events SET trace_id=''")
            report = pool.submit(reader.compare, SCOPE).result(2)
        version, = report["versions"]
        assert version["failed"] == version["timeouts"] == version["responses"] == 1
        assert version["confirmed"] == 0 and version["pending"] == 0
        assert "private" not in str(report)
    finally:
        stream.close()


def test_video_coverage_includes_bundles_and_omits_interpretation(make):
    from wechat_agent.observability import point

    rt = make()
    stream, reader = install(rt)
    cases = [("clip", "video", "transfer", ""), ("bundle", "forward_bundle", "transfer", "hit"),
             ("only_image", "forward_bundle", "interpret", "too_long"),
             ("oversize", "text", "transfer", "too_large_after_compress")]
    try:
        for key, kind, mode, reason in cases:
            def response(**kwargs):
                point("media", name=mode, reason=reason, status="skipped" if reason.startswith("too") else "ok")
                return LLMResponse(content="测试素材" + key)
            rt.provider.chat.side_effect = response
            result = rt.handle_event(message(key, key, group=True))
            cmd = rt.poll_next_outbound(0, instance_id="desktop")
            confirm(rt, cmd)
            payload = {"items": [{"kind": "image"}, {"kind": "video" if key == "bundle" else "image"}]}
            with rt.db.transaction() as conn:
                conn.execute("UPDATE outbound_commands SET kind=?,text=? WHERE command_id=?",
                             (kind, json.dumps(payload), result.outbound_ids[0]))
        assert stream.flush()
        data, = reader.compare(SCOPE)["versions"]
        assert data["video"]["eligible"] == 3 and data["video"]["confirmed"] == 2
        assert data["video"]["reasons"] == {"too_large_after_compress": 1}
        assert data["video"]["rate"] is None
    finally:
        stream.close()


def test_percentiles_skip_coalesced_members_and_background(make):
    rt = make()
    stream, reader = install(rt)
    try:
        for index in range(22):
            eid = f"trial-{index}"
            rt.provider.chat.return_value = LLMResponse(content="回复" + eid)
            rt.handle_event(message(eid, eid, group=True))
            confirm(rt, rt.poll_next_outbound(0, instance_id="desktop"))
            usage(rt, eid, "reported", 100)
        rt.handle_event(replace(message("ambient", "随便聊聊", group=True, user="bob"), mentioned=False))
        assert stream.flush()
        with rt.db.transaction() as conn:
            conn.execute("UPDATE inbound_events SET leader_trace_id=(SELECT trace_id FROM inbound_events "
                         "WHERE event_id='trial-0') WHERE event_id='trial-21'")
            conn.execute("UPDATE outbound_commands SET status='uncertain' WHERE trace_id="
                         "(SELECT trace_id FROM inbound_events WHERE event_id='trial-20')")
        with sqlite3.connect(stream.path) as conn:
            rows = conn.execute("SELECT trace,started FROM events WHERE stage='ingress' ORDER BY started").fetchall()
        with rt.db.transaction() as conn:
            for index, (key, start) in enumerate(rows):
                conn.execute("UPDATE outbound_commands SET updated_at=? WHERE trace_id=?", (start + index + 1, key))
        group, = reader.compare(SCOPE)["versions"]
        assert group["confirmed"] == 20 and group["responses"] == 21
        assert group["followers"] == group["uncertain"] == group["skipped"] == 1
        assert group["latency"] == dict(count=20, p50_ms=10000, p95_ms=19000)
        assert group["confirmation_rate"] == pytest.approx(20 / 21, abs=0.0001)
        assert group["fees"]["reported_nano"] == 2100
        assert group["fees"]["reported_per_confirmed_nano"] == 105
        assert group["models"] and "private" not in str(group)
        tag = next(k for k in group["models"] if k != "unknown")
        assert reader.compare(SCOPE, model=tag)["versions"][0]["confirmed"] == 20
    finally:
        stream.close()


def test_comparison_handles_absent_sidecar_and_rejects_unbounded_filters(make):
    rt = make()
    stream, reader = install(rt)
    rt.handle_event(message("a", group=True))
    stream.close()
    stream.path.unlink()
    with pytest.raises(ValueError):
        reader.compare(SCOPE, hours=0)
    with pytest.raises(ValueError):
        reader.compare(SCOPE, hours=24 * 31)
    with pytest.raises(ValueError):
        reader.compare(SCOPE, route="not a route")
    assert not stream.path.exists()
    group, = reader.compare(SCOPE)["versions"]
    assert group["pending"] == 1 and group["version"] == "unknown"
    assert not stream.path.exists()


def test_two_releases_filter_same_scope_and_mark_coverage_loss(make):
    rt = make()
    rt.set_group_enabled("g@chatroom", True)
    rt.provider.chat.return_value = LLMResponse(content="未开启追踪时的回复")
    rt.handle_event(message("unobserved", "第一条", group=True))
    rt.provider.chat.return_value = LLMResponse(content="启用追踪后的回复")
    stream, reader = install(rt)
    try:
        rt.handle_event(message("a", "/帮助", group=True))
        assert stream.flush()
        (rt.config.data_dir / "deploy_state" / "deployed_sha").write_text("b" * 40)
        rt.handle_event(message("b", group=True))
        rt.handle_event(message("dm"))
        assert stream.flush()
        all_rows = reader.compare(SCOPE)
        assert all_rows["total"] == 3 and all_rows["observed"] == 2 and all_rows["complete"] == 2
        assert [v["version"] for v in all_rows["versions"]] == ["b" * 12, VERSION[:12]]
        assert all(v["policies"] and "unknown" not in v["policies"] for v in all_rows["versions"])
        v, = reader.compare(SCOPE, route="command", kind="text", adapter=ADAPTER)["versions"]
        assert v["version"] == VERSION[:12] and v["routes"] == {"command": 1}
        assert not reader.compare(SCOPE, version="b" * 12, route="command")["versions"]
        short = reader.compare(SCOPE, limit=1)
        assert short["total"] == 3 and short["truncated"] and short["scanned"] == 1
        stream.close()
        with sqlite3.connect(stream.path) as c:
            c.execute("DELETE FROM events WHERE stage='ingress'")
        loss = reader.compare(SCOPE)
        missing, = loss["versions"]
        assert loss["observed"] == 0 and loss["complete"] == 0
        assert missing["version"] == "unknown" and missing["incomplete"] == 2
        assert missing["pending"] == 2
    finally:
        stream.close()


def test_retries_model_and_delivery_are_separate_from_real_failures(make):
    from wechat_agent.providers.base import retry_connection

    class Client:
        attempts = 0

        @retry_connection
        def chat(self, **kwargs):
            self.attempts += 1
            if self.attempts in (1, 2):
                raise httpx.ConnectError("private-error")
            return LLMResponse(content="一条回复")

    rt = make()
    stream, reader = install(rt)
    rt.provider.chat.side_effect = Client().chat
    try:
        rt.handle_event(message("r1", group=True))
        cmd = rt.poll_next_outbound(0, instance_id="desktop")
        confirm(rt, cmd, ok=False)
        confirm(rt, rt.poll_next_outbound(0, instance_id="desktop"))
        assert stream.flush()
        version, = reader.compare(SCOPE)["versions"]
        assert version["retries"]["recovered"] == version["retries"]["requests"] == 1
        assert version["retries"]["extra_attempts"] == 2
        assert version["retries"]["extra_ms"] >= 1100
        assert version["reclaims"] == version["retried_commands"] == version["recovered_commands"] == 1
        assert version["commands"] == version["confirmed"] == 1 and version["failed"] == 0
        assert version["stages"]["lease"]["count"] == version["stages"]["receipt"]["count"] == 1
        assert version["stages"]["model"]["count"] == 1
    finally:
        stream.close()
