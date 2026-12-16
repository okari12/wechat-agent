import json
import threading
import time
from unittest.mock import Mock

import pytest

from wechat_agent.config import AgentConfig
from wechat_agent.core.session import SessionRuntime
from wechat_agent.core.tools import ToolRegistry
from wechat_agent.storage.db import Database
from wechat_agent.tools.web import load_last_share, save_last_share
from wechat_agent.types import InboundEvent, OutboundItem

ROOM = "news@chatroom"
SCOPE = "group:" + ROOM
URL = "https://example.org/article"


@pytest.fixture
def rt(tmp_path):
    cfg = AgentConfig(data_dir=tmp_path, auto_url_async=True, group_cooldown_s=0, agent_token="fake")
    db = Database(cfg.db_path)
    runtime = SessionRuntime(config=cfg, db=db, provider=Mock(), registry=ToolRegistry())
    runtime.set_group_enabled(ROOM, True)
    with db.transaction() as conn:
        conn.execute("INSERT OR REPLACE INTO group_settings(scope_id,conversation_id,auto_url_summary,updated_at) "
                     "VALUES(?,?,1,1)", (SCOPE, ROOM))
    save_last_share(db, SCOPE, {"text": "old"})
    runtime.progress = Mock()
    yield runtime
    runtime.wait_for_inflight(3)
    runtime._url_executor.shutdown()
    db.close()


def send(rt, eid="a"):
    return rt.handle_event(InboundEvent(eid, ROOM, True, "alice", "Alice", URL))


def task(rt, eid="a"):
    with rt.db.read() as c:
        return dict(c.execute("SELECT * FROM inbox_tasks WHERE event_id=?", (eid,)).fetchone())


def card(**kwargs):
    media = kwargs["media_dir"]
    media.mkdir(parents=True, exist_ok=True)
    photo = media / "photo.jpg"
    photo.write_bytes(b"picture")
    return "note", (OutboundItem(kind="image", media_file=photo.name, media_url="/wechat/agent/media/photo.jpg"),), {
        "url": URL, "text": "new", "image_paths": [str(photo)]}


@pytest.mark.parametrize("change", ["group", "summary", "permission", "ownership", "none"])
def test_async_progress_and_last_moment_policy(rt, monkeypatch, change):
    waiting, proceed = threading.Event(), threading.Event()

    def build(**kwargs):
        data = card(**kwargs)
        waiting.set()
        assert proceed.wait(4)
        return data

    monkeypatch.setattr("wechat_agent.core.session.build_auto_url_reply", build)
    try:
        assert send(rt).reason == "auto_url_async_dispatched" and waiting.wait(1)
        assert task(rt)["status"] == "running"
        assert rt.progress.call_args.args[1] == "解析链接"
        assert not rt.wait_for_inflight(0)
        with rt.db.transaction() as c:
            if change == "group":
                rt.set_group_enabled(ROOM, False)
            elif change == "summary":
                c.execute("UPDATE group_settings SET auto_url_summary=0")
            elif change == "permission":
                c.execute("UPDATE group_settings SET disabled_tools_json=?", (json.dumps(["read_url"]),))
            elif change == "ownership":
                c.execute("UPDATE inbox_tasks SET job_owner='other' WHERE event_id='a'")
    finally:
        proceed.set()
    assert rt.wait_for_inflight(3)
    if change == "none":
        assert task(rt)["status"] == "done" and load_last_share(rt.db, SCOPE)["text"] == "new"
        assert rt.progress.call_args.args[1] == "等待发送"
        assert rt.poll_next_outbound(0)["id"] == rt.progress.call_args.args[2][0]
        assert (rt.config.media_dir / "photo.jpg").is_file()
    else:
        assert task(rt)["status"] == ("running" if change == "ownership" else "dropped")
        assert rt.poll_next_outbound(0) is None
        assert load_last_share(rt.db, SCOPE)["text"] == "old"
        assert not list(rt.config.media_dir.rglob("photo.jpg"))


def test_rejected_submit_releases_all_claims(rt, monkeypatch):
    fake = Mock(side_effect=RuntimeError("rejected"))
    with monkeypatch.context() as m:
        m.setattr(rt._url_executor, "submit", fake)
        assert send(rt).reason == "auto_url_dispatch_failed"
    assert rt.wait_for_inflight(0) and task(rt)["status"] == "failed"
    monkeypatch.setattr("wechat_agent.core.session.build_auto_url_reply", card)
    assert send(rt, "b").reason == "auto_url_async_dispatched"
    assert rt.wait_for_inflight(2) and rt.poll_next_outbound(0)


@pytest.mark.parametrize("failure", ["cache", "commit", "unreadable"])
def test_fast_finish_never_overwrites_progress_or_mutates_committed_task(rt, monkeypatch, failure):
    def immediate(fn, *a):
        fn(*a)

    monkeypatch.setattr(rt._url_executor, "submit", immediate)
    monkeypatch.setattr("wechat_agent.core.session.build_auto_url_reply", card)
    if failure == "cache":
        monkeypatch.setattr(rt, "_persist_scope_url_seen", Mock(side_effect=RuntimeError("cache")))
    if failure == "commit":
        monkeypatch.setattr(rt, "_record_bot_silver_in_tx", Mock(side_effect=ValueError("private")))
    if failure == "unreadable":
        monkeypatch.setattr("wechat_agent.core.session.build_auto_url_reply", Mock(return_value=("", (), None)))
    send(rt)
    assert rt.wait_for_inflight(0)
    stages = [c.args[1] for c in rt.progress.call_args_list]
    assert stages[:2] == ["收到消息", "解析链接"] and len(stages) == 3
    assert "private" not in task(rt)["error"]
    if failure == "cache":
        assert stages[-1] == "等待发送" and task(rt)["status"] == "done"
        assert rt.poll_next_outbound(0) and load_last_share(rt.db, SCOPE)["text"] == "new"
    else:
        assert stages[-1] == ("无需回复" if failure == "unreadable" else "解析失败")
        assert not rt.poll_next_outbound(0) and load_last_share(rt.db, SCOPE)["text"] == "old"
        assert not list(rt.config.media_dir.rglob("photo.jpg"))


@pytest.mark.parametrize("state", ["recover", "exhausted", "broken", "revoked"])
def test_restart_fences_old_worker_and_bounds_recovery(rt, monkeypatch, state):
    queued = []
    parser = Mock(side_effect=card)
    monkeypatch.setattr(rt._url_executor, "submit", lambda *args: queued.append(args))
    monkeypatch.setattr("wechat_agent.core.session.build_auto_url_reply", parser)
    send(rt)
    assert task(rt)["job_attempts"] == 1 and len(queued) == 1
    assert not rt.link_jobs.recover(parser)
    with rt.db.transaction() as c:
        c.execute("UPDATE inbox_tasks SET job_until=1")
        if state == "exhausted":
            c.execute("UPDATE inbox_tasks SET job_attempts=2")
        elif state == "broken":
            c.execute("UPDATE inbox_tasks SET payload_json=?", (json.dumps({"auto_url": URL}),))
        elif state == "revoked":
            c.execute("UPDATE group_settings SET disabled_tools_json='[\"url_summary\"]'")
    rt.scheduler.tick_once()
    for fn, *args in reversed(queued):
        fn(*args)
    assert rt.wait_for_inflight(0)
    assert parser.call_count == (1 if state == "recover" else 0)
    assert task(rt)["status"] == ("done" if state == "recover" else "dropped")
    assert task(rt)["job_attempts"] <= 2 and not task(rt)["job_owner"]
    with rt.db.read() as c:
        count = c.execute("SELECT COUNT(*) FROM outbound_commands").fetchone()[0]
        assert count == (len(rt.progress.call_args.args[2]) if state == "recover" else 0)


def test_after_commit_notification_does_not_delete_media(rt, monkeypatch):
    monkeypatch.setattr(rt, "_notify_outbound", Mock(side_effect=RuntimeError("closed")))
    monkeypatch.setattr("wechat_agent.core.session.build_auto_url_reply", card)
    send(rt)
    assert rt.wait_for_inflight(2)
    assert task(rt)["status"] == "done"
    assert rt.progress.call_args.args[1] == "等待发送"
    assert (rt.config.media_dir / "photo.jpg").read_bytes() == b"picture"


def test_cached_preview_survives_cancelled_first_share(rt, monkeypatch):
    from pathlib import Path
    from wechat_agent.tools import web

    url = "https://www.xiaohongshu.com/explore/aaaabbbb0000111122223333"
    def fetch(url, media_dir, **kwargs):
        data = card(media_dir=media_dir)
        rt.set_group_enabled(ROOM, False)
        return data

    parser = Mock(side_effect=fetch)
    monkeypatch.setattr(web, "parse_xiaohongshu_rich", parser)
    web.clear_url_result_cache()
    try:
        for eid in ("stopped", "next"):
            rt.set_group_enabled(ROOM, True)
            rt.handle_event(InboundEvent(eid, ROOM, True, "alice", "Alice", url))
            assert rt.wait_for_inflight(2)
        assert parser.call_count == 1
        assert task(rt, "stopped")["status"] == "dropped"
        assert task(rt, "next")["status"] == "done"
        assert rt.poll_next_outbound(0)
        assert not list(rt.config.media_dir.glob(".link-*"))
        assert Path(load_last_share(rt.db, SCOPE)["image_paths"][0]).read_bytes() == b"picture"
    finally:
        web.clear_url_result_cache()


def test_newer_url_success_during_restart_makes_recovery_redundant(rt, monkeypatch):
    queued = []
    with monkeypatch.context() as m:
        m.setattr(rt._url_executor, "submit", lambda *args: queued.append(args))
        m.setattr("wechat_agent.core.session.build_auto_url_reply", card)
        send(rt)
    with rt.db.transaction() as c:
        c.execute("UPDATE inbox_tasks SET job_until=1")
    with rt._rate_lock:
        rt._recent_scope_urls.clear()
    monkeypatch.setattr("wechat_agent.core.session.build_auto_url_reply", card)
    with monkeypatch.context() as m:
        m.setattr(rt._url_executor, "submit", lambda fn, *a: fn(*a))
        send(rt, "b")
    assert task(rt, "b")["status"] == "done"
    rt.link_jobs.recover(card)
    for fn, *args in queued:
        fn(*args)
    assert rt.wait_for_inflight(2)
    assert task(rt)["error"] == "auto_url_duplicate_skipped"


def test_graceful_shutdown_obeys_timeout_and_keeps_background_io_alive(rt, monkeypatch):
    arrived, release = threading.Event(), threading.Event()
    def waiting(**kw):
        arrived.set()
        assert release.wait(2)
        return card(**kw)

    monkeypatch.setattr("wechat_agent.core.session.build_auto_url_reply", waiting)
    try:
        send(rt)
        assert arrived.wait(1)
        assert not rt.drain(0)
    finally:
        release.set()
    assert rt.wait_for_inflight(2) and task(rt)["status"] == "done"
    assert rt.drain(0)


def test_card_title_url_is_not_the_target_and_wall_allows_retry(rt, monkeypatch):
    from wechat_agent.tools import web

    web.clear_url_result_cache()
    page = Mock(return_value={"title": "访客验证", "content": "请完成验证"})
    monkeypatch.setattr(web, "fetch_url_text", page)
    xml = ("<msg><appmsg><title>其他 https://example.org/unrelated</title>"
           f"<des>可用的描述</des><url>{URL}</url></appmsg></msg>")
    rt.handle_event(InboundEvent("card", ROOM, True, "alice", "Alice", "", raw_msg_type="49", raw_payload=xml))
    assert rt.wait_for_inflight(3)
    assert page.call_args.args[0] == URL
    assert not rt._is_scope_url_seen(SCOPE, URL, now=time.time())
    assert not web._URL_RESULT_CACHE
    page.return_value = {"title": "正常文章", "url": URL, "content": "这是真实的正文"}
    rt.provider.chat.return_value.content = "正常摘要"
    send(rt, "retry")
    assert rt.wait_for_inflight(3)
    assert page.call_count == 2 and rt.provider.chat.call_count == 1
    web.clear_url_result_cache()


@pytest.mark.parametrize("raw_type,structured", [
    ("文件/链接/卡片", True), ("49", True), ("1", False), ("text", False), ("unknown", False),
])
def test_recovered_card_uses_original_envelope_only(rt, monkeypatch, raw_type, structured):
    queued = []
    monkeypatch.setattr(rt._url_executor, "submit", lambda *args: queued.append(args))
    parser = Mock(return_value=("note", (), None))
    monkeypatch.setattr("wechat_agent.core.session.build_auto_url_reply", parser)
    xml = (f"<msg><appmsg><title>卡片内容</title><des>来源</des><url>{URL}</url></appmsg></msg>")
    rt.handle_event(InboundEvent("card", ROOM, True, "alice", "Alice", URL,
                                 raw_msg_type=raw_type, raw_payload=xml))
    assert len(queued) == 1
    with rt.db.transaction() as conn:
        conn.execute("UPDATE inbox_tasks SET job_until=1")
    rt.link_jobs.recover(parser)
    for fn, *args in reversed(queued):
        fn(*args)
    assert rt.wait_for_inflight(1) and parser.call_count == 1
    source = parser.call_args.kwargs["card"]
    if structured:
        assert source.title == "卡片内容" and source.description == "来源" and source.url == URL
    else:
        assert source is None


@pytest.mark.parametrize("reason", ["access", "ttl"])
def test_auto_cannot_republish_private_or_uncacheable_source_under_clean_url(rt, reason, monkeypatch):
    monkeypatch.setattr("wechat_agent.core.session.build_auto_url_reply", card)
    if reason == "ttl":
        from dataclasses import replace
        rt.config = replace(rt.config, url_cache_ttl_s=0)
    url = URL + ("?token=fixture" if reason == "access" else "")
    rt.handle_event(InboundEvent("a", ROOM, True, "alice", "Alice", url))
    assert rt.wait_for_inflight(3) and task(rt)["status"] == "done"
    assert load_last_share(rt.db, SCOPE)["text"] == "old"
    assert rt.poll_next_outbound(0)
