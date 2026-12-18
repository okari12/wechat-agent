"""Exercise daily task ownership, failures and the last permission check on synthetic groups."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from test_phase2_tools import _make_rt
from wechat_agent.core.scheduler import TZ_CN, claim_due_digests
from wechat_agent.types import OutboundItem, ToolResult

ROOM = "daily@chatroom"
SCOPE = "group:" + ROOM


@pytest.fixture
def rt(tmp_path):
    runtime, _ = _make_rt(tmp_path)
    runtime.set_group_enabled(ROOM, True)
    with runtime.db.transaction() as conn:
        conn.execute("INSERT INTO group_settings (scope_id,conversation_id,digest_time,updated_at) "
                     "VALUES (?,?,'00:00',1)", (SCOPE, ROOM))
    yield runtime
    runtime.db.close()


def setup_tools(rt, monkeypatch, before_cloud=None, before_summary=None):
    def summary(ctx, args):
        assert not ctx.actor.is_admin and ctx.actor.kind == "system"
        assert not ctx.db._conn.in_transaction
        ctx.config.media_dir.mkdir(exist_ok=True)
        (ctx.config.media_dir / "gr_1234567890abcdef1234567890abcdef.png").write_bytes(b"png")
        if before_summary:
            before_summary()
        return ToolResult(
            ok=True,
            display_text="摘要",
            outbound_media=(
                OutboundItem(kind="image", media_file="gr_1234567890abcdef1234567890abcdef.png"),
            ),
        )

    def cloud(ctx, args):
        ctx.config.media_dir.mkdir(exist_ok=True)
        (ctx.config.media_dir / "wc_1234567890ab.png").write_bytes(b"png")
        if before_cloud:
            before_cloud()
        return ToolResult(ok=True, display_text="词云",
                          outbound_media=(OutboundItem(kind="image", media_file="wc_1234567890ab.png"),))

    fns = [Mock(side_effect=fn) for fn in (summary, cloud)]
    for name, fn in zip(("group_summary", "group_wordcloud"), fns):
        monkeypatch.setitem(rt.registry._by_name, name, replace(rt.registry.get(name), handler=fn))
    return fns


def deliveries(rt):
    with rt.db.read() as c:
        return c.execute("SELECT kind,text,media_file FROM outbound_commands").fetchall()


@pytest.mark.parametrize("change", ["group", "scope", "clock", "peers", "schedule", "version"])
def test_invalid_claim_does_not_begin(rt, monkeypatch, change):
    a, b = setup_tools(rt, monkeypatch)
    args = claim_due_digests(rt.db)[0]
    if change == "scope":
        args = ("group:other", *args[1:])
    if change == "group":
        rt.set_group_enabled(ROOM, False)
    if change == "peers":
        rt.allowed_peers = set()
    if change == "clock":
        args = (*args[:2], "2000-01-01")
    with rt.db.transaction() as c:
        if change == "schedule":
            c.execute("UPDATE group_settings SET digest_time=''")
        if change == "version":
            c.execute("UPDATE group_settings SET digest_last_date=''")
    rt.run_daily_digest(*args)
    assert not deliveries(rt)
    a.assert_not_called()
    b.assert_not_called()


@pytest.mark.parametrize("change", ["group", "peers", "schedule", "summary", "all", "version", "none"])
def test_daily_output_filtered_again_in_commit(rt, monkeypatch, change):
    def change_during_generation():
        if change == "group":
            rt.set_group_enabled(ROOM, False)
        if change == "peers":
            rt.allowed_peers = set()
        with rt.db.transaction() as c:
            if change == "schedule":
                c.execute("UPDATE group_settings SET digest_time=''")
            if change == "version":
                c.execute("UPDATE scopes SET context_version=context_version+1")
            if change in ("summary", "all"):
                value = {"summary": '["group_summary"]', "all": '["词云","总结"]'}[change]
                c.execute("UPDATE group_settings SET disabled_tools_json=?", (value,))

    a, b = setup_tools(rt, monkeypatch, before_summary=change_during_generation)
    args = claim_due_digests(rt.db)[0]
    rt.run_daily_digest(*args)
    rt.run_daily_digest(*args)
    output = deliveries(rt)
    text = "".join(r["text"] for r in output)
    assert a.call_count == 1
    assert b.call_count == 0
    assert ("摘要" in text) == (change == "none")
    assert (rt.config.media_dir / "gr_1234567890abcdef1234567890abcdef.png").exists() == (change == "none")
    if change != "none":
        assert not output


def test_failure_of_one_part_allows_other_part_and_cannot_repeat(rt, monkeypatch):
    import wechat_agent.core.digest as digest_mod
    monkeypatch.setattr(digest_mod, "_PARTS", ("group_summary", "group_wordcloud"))

    def provider_down():
        raise RuntimeError("synthetic failure")
    a, b = setup_tools(rt, monkeypatch, before_summary=provider_down)
    args = claim_due_digests(rt.db)[0]
    rt.run_daily_digest(*args)
    assert any("词云" in row["text"] for row in deliveries(rt))
    assert claim_due_digests(rt.db) == []
    assert a.call_count == b.call_count == 1


def test_claim_checks_group_binding_and_uses_china_time(rt):
    with rt.db.transaction() as conn:
        conn.execute("UPDATE group_settings SET conversation_id='another'")
    assert claim_due_digests(rt.db) == []
    with rt.db.transaction() as conn:
        conn.execute("UPDATE group_settings SET conversation_id=?,digest_time='22:00'", (ROOM,))
    china = datetime(2026, 8, 6, 22, 30, tzinfo=TZ_CN)
    assert claim_due_digests(rt.db, now_dt=china.astimezone(timezone.utc)) == [(SCOPE, ROOM, "2026-08-06")]
    assert claim_due_digests(rt.db, now_dt=china - timedelta(days=1)) == []


def test_two_callbacks_cannot_start_two_generations(rt, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    started, finish = Event(), Event()

    def pause():
        started.set()
        assert finish.wait(4)

    a, b = setup_tools(rt, monkeypatch, before_summary=pause)
    args = claim_due_digests(rt.db)[0]
    with ThreadPoolExecutor(max_workers=2) as pool:
        future = pool.submit(rt.run_daily_digest, *args)
        try:
            assert started.wait(1)
            pool.submit(rt.run_daily_digest, *args).result(1)
            assert not deliveries(rt)
        finally:
            finish.set()
        future.result()
    assert a.call_count == 1 and b.call_count == 0 and deliveries(rt)


def test_failed_publication_rolls_back_and_cleans_generated_report(rt, monkeypatch):
    setup_tools(rt, monkeypatch)
    original = rt._enqueue_outbound_in_tx

    def fail(*a, **kw):
        original(*a, **kw)
        raise RuntimeError("simulated commit failure")

    monkeypatch.setattr(rt, "_enqueue_outbound_in_tx", fail)
    args = claim_due_digests(rt.db)[0]
    with pytest.raises(RuntimeError, match="simulated"):
        rt.run_daily_digest(*args)
    assert not deliveries(rt)
    assert not (rt.config.media_dir / "gr_1234567890abcdef1234567890abcdef.png").exists()
