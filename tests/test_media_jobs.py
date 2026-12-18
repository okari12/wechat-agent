"""Bounded, post-commit background vision and disk maintenance."""
import json
import os
import threading
from dataclasses import replace

import pytest

from test_session_hooks import make, message
from wechat_agent.types import LLMResponse, MediaAttachment, OutboundItem

ROOM = "g@chatroom"
SCOPE = "group:" + ROOM


def setup(make):
    rt = make()
    rt.config = replace(rt.config, auto_image_caption=True, media_max_age_s=3600, media_max_bytes=1024)
    rt.set_group_enabled(ROOM, True)
    rt.config.media_dir.mkdir(exist_ok=True)
    return rt


def image(rt, key, media_id=None, path=None):
    path = path or rt.config.media_dir / ((media_id or key) + ".jpg")
    path.write_bytes(b"synthetic")
    att = MediaAttachment("image", local_path=str(path), media_id=media_id or key)
    return replace(message(key, "[图片]", group=True, user="bob"), mentioned=False, media=(att,))


def test_caption_waits_for_commit_rollback_never_starts_vision(make):
    rt = setup(make)
    entered = threading.Event()
    rt.planner_provider.chat.side_effect = lambda **kw: entered.set() or LLMResponse(content="图")
    with pytest.raises(RuntimeError):
        with rt.db.transaction():
            rt.handle_event(image(rt, "drop"))
            assert not entered.wait(.1)
            raise RuntimeError("rollback")
    assert rt.wait_for_inflight(1) and not entered.is_set()
    with rt.db.transaction():
        rt.handle_event(image(rt, "keep"))
        assert not entered.wait(.1)
    assert entered.wait(1) and rt.drain(2)
    assert rt.planner_provider.chat.call_count == 1


def test_bounds_coalesces_and_drains(make):
    rt = setup(make)
    waiting = threading.Event()
    release = threading.Event()

    def block(**kwargs):
        waiting.set()
        assert release.wait(4)
        return LLMResponse(content="合成描述")

    rt.planner_provider.chat.side_effect = block
    try:
        rt.handle_event(image(rt, "a", "same"))
        assert waiting.wait(1)
        rt.handle_event(image(rt, "b", "same"))
        for i in range(40):
            result = rt.handle_event(image(rt, f"pending-{i}"))
            assert result.ambient_only
        stats = rt.media_jobs.stats()
        assert stats["coalesced"] == 1 and stats["dropped"] > 0
        assert 0 < stats["active"] <= 3 and stats["pending"] <= 24
        assert not rt.wait_for_inflight(0)
    finally:
        release.set()
    assert rt.wait_for_inflight(3) and rt.drain(2)
    assert rt.media_jobs.stats()["pending"] == 0
    assert rt.planner_provider.chat.call_count == 24
    with rt.db.read() as c:
        assert c.execute("SELECT count(*) FROM normalized_messages "
                         "WHERE media_id='same' AND media_summary='合成描述'").fetchone()[0] == 2


def test_no_writeback_after_group_disabled_and_no_identifiers_in_error_logs(make, capsys):
    rt = setup(make)
    def disable(**kw):
        rt.set_group_enabled(ROOM, False)
        return LLMResponse(content="不应写入")
    rt.planner_provider.chat.side_effect = disable
    rt.handle_event(image(rt, "disabled"))
    assert rt.wait_for_inflight(1)
    with rt.db.read() as c:
        assert not c.execute("SELECT 1 FROM normalized_messages WHERE media_summary!=''").fetchone()
    rt.set_group_enabled(ROOM, True)
    rt.planner_provider.chat.side_effect = ValueError("sensitive_text")
    rt.handle_event(image(rt, "sensitive_id"))
    assert rt.drain(2)
    assert "sensitive" not in capsys.readouterr().out


def test_quota_ignores_queued_batch_voice_and_active_paths(make):
    rt = setup(make)
    hold, busy = threading.Event(), threading.Event()
    rt.planner_provider.chat.side_effect = lambda **k: (busy.set(), hold.wait(3), LLMResponse(content="ok"))[-1]
    root = rt.config.media_dir
    names = ("card.mp4", "one.jpg", "two.jpg", "clip.wav", "in-use.jpg", "old.jpg")
    try:
        rt.handle_event(image(rt, "in-use"))
        assert busy.wait(1)
        for name in names:
            file = root / name
            file.write_bytes(b"test")
            os.utime(file, (1, 1))
        with rt.db.transaction() as c:
            data = json.dumps({"items": [{"mediaUrl": "/wechat/agent/media/card.mp4"}]})
            rt._enqueue_outbound_in_tx(c, conversation_id=ROOM, items=(OutboundItem("forward_bundle", data),))
            rt._enqueue_outbound_in_tx(c, conversation_id=ROOM, items=tuple(
                OutboundItem("image", media_url="/wechat/agent/media/" + f) for f in ("one.jpg", "two.jpg")))
            rt._enqueue_outbound_in_tx(c, conversation_id=ROOM, items=(
                OutboundItem("voice", media_file=json.dumps(["clip.wav"])),))
        assert rt.media_jobs.prune() == 1
        assert not (root / "old.jpg").exists()
        assert all((root / f).exists() for f in names[:-1])
    finally:
        hold.set()
        rt.drain(2)


def test_cleanup_starts_after_commit_and_does_not_hold_db_write_lock(make, monkeypatch):
    rt = setup(make)
    rt.config = replace(rt.config, auto_image_caption=False)
    rt.media_jobs._ingested = 49
    busy, release = threading.Event(), threading.Event()
    def cleanup():
        busy.set()
        assert release.wait(2)
        return 1
    monkeypatch.setattr(rt.media_jobs, "prune", cleanup)
    try:
        with rt.db.transaction():
            rt.handle_event(image(rt, "trigger"))
            assert not busy.wait(.1)
        assert busy.wait(1)
        with rt.db.transaction() as c:
            assert c.execute("SELECT count(*) FROM inbound_events").fetchone()[0] == 1
        assert rt.media_jobs.stats()["cleaning"]
    finally:
        release.set()
        rt.drain(2)


def test_service_diagnostics_require_auth_and_only_expose_counters(make):
    import httpx
    from wechat_agent.gateway.http_server import make_http_server
    from wechat_agent.observability import enable
    rt = setup(make)
    enable(rt)
    srv = make_http_server(rt, host="127.0.0.1", port=0)
    worker = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    worker.start()
    try:
        address = "http://127.0.0.1:%d/wechat/agent/diagnostics" % srv.server_port
        with httpx.Client(trust_env=False) as client:
            assert client.get(address).status_code == 401
            result = client.get(address, headers={"Authorization": "Bearer test-only"})
            assert result.status_code == 200
            metrics = result.json()
            assert metrics["media"]["pending"] == 0
            assert metrics["trace"]["errors"] == 0
            assert "test-only" not in result.text and ROOM not in result.text
    finally:
        srv.shutdown()
        srv.server_close()
        rt.drain(2)
