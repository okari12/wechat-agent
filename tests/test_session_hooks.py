"""A failed observer must not change committed business facts."""
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from unittest.mock import Mock

import pytest

from wechat_agent.config import AgentConfig
from wechat_agent.core.session import SessionRuntime
from wechat_agent.core.tools import ToolRegistry
from wechat_agent.storage.db import Database
from wechat_agent.tools.all import register_all_tools
from wechat_agent.types import InboundEvent, LLMResponse


def message(eid, text="你好", *, group=False, user="alice"):
    return InboundEvent(eid, "g@chatroom" if group else user, group, user, "private-name", text, mentioned=group)


@pytest.fixture
def make(tmp_path):
    dbs = []

    def runtime(**kwargs):
        cfg = AgentConfig(data_dir=tmp_path / str(len(dbs)), admin_user_id="alice", agent_token="test-only",
                          burst_quiet_s=0, group_cooldown_s=0, managed_console=True)
        reg = ToolRegistry()
        register_all_tools(reg, config=cfg)
        db = Database(cfg.db_path)
        dbs.append(db)
        provider = Mock()
        provider.chat.return_value = LLMResponse(content="好的，我听到了。")
        return SessionRuntime(config=cfg, db=db, provider=provider, registry=reg, **kwargs)
    yield runtime
    for db in dbs:
        db.close()


def fail(*a, **kw):
    raise RuntimeError("private-content")


@pytest.mark.parametrize("phase", ["收到消息", "生成回复", "等待发送", "无需回复", "生成失败"])
def test_progress_cannot_leak_worker_slot_or_mask_failure(make, phase, caplog):
    rt = make()
    observed = []

    def progress(eid, name, *args):
        observed.append(name)
        if name == phase:
            fail()

    rt.progress = progress
    if phase == "生成失败":
        rt._handle_event_inner = Mock(side_effect=ValueError("original"))
        with pytest.raises(ValueError, match="original"):
            rt.handle_event(message("a"))
    elif phase == "无需回复":
        assert not rt.handle_event(message("a", group=True)).accepted
    else:
        assert rt.handle_event(message("a")).outbound_ids
        assert rt.poll_next_outbound(0)
    assert phase in observed and rt.wait_for_inflight(0)
    assert "private-content" not in caplog.text


def test_feedback_failure_cannot_prevent_wakeup_or_commit(make):
    rt = make()
    rt.lesson_store.record_feedback = Mock(side_effect=fail)
    rt._notify_outbound = Mock(wraps=rt._notify_outbound)
    result = rt.handle_event(message("correction", "刚才那句你别记这个"))
    assert rt.lesson_store.record_feedback.called and rt._notify_outbound.called
    assert rt.wait_for_inflight(0)
    assert rt.poll_next_outbound(0)["id"] == result.outbound_ids[0]
    with rt.db.read() as c:
        assert c.execute("SELECT status FROM inbox_tasks").fetchone()[0] == "done"


def test_immutable_ordered_events_after_commit_and_dedupe(make, caplog):
    from wechat_agent.core.hooks import SessionHooks
    turns, commands = [], []
    callbacks = [fail, turns.append]
    rt = make(hooks=SessionHooks(after_turn_commit=callbacks, after_command_commit=(commands.append,)))
    callbacks.clear()
    rt.set_group_enabled("g@chatroom", True)
    event = message("q", "private-text")
    first = rt.handle_event(event)
    assert rt.handle_event(event).duplicate
    assert len(turns) == 1 and turns[0].outbound_ids == first.outbound_ids
    with pytest.raises(FrozenInstanceError):
        turns[0].event_id = "new"
    assert "private-" not in str(turns) and "private-content" not in caplog.text
    denied = rt.handle_event(message("denied", "/开群 其他群", group=True, user="bob"))
    assert len(commands) == 1 and commands[0].outbound_ids == denied.outbound_ids
    assert not commands[0].authorized and not commands[0].ok
    rt.handle_event(message("help", "/帮助"))
    assert commands[-1].authorized and commands[-1].ok and len(turns) == 1


def test_nested_transaction_dispatches_only_after_outermost_commit(make):
    from wechat_agent.core.hooks import SessionHooks
    observed = []

    def observe(event):
        reader = sqlite3.connect(rt.db.db_path)
        try:
            count = reader.execute("SELECT count(*) FROM turns WHERE turn_id=?", (event.turn_id,)).fetchone()[0]
            observed.append((event.event_id, count))
        finally:
            reader.close()

    rt = make(hooks=SessionHooks(after_turn_commit=(observe,)))
    with pytest.raises(RuntimeError):
        with rt.db.transaction():
            rt.handle_event(message("rollback"))
            assert observed == []
            raise RuntimeError("rollback")
    assert not observed and rt.poll_next_outbound(0) is None
    with rt.db.transaction():
        rt.handle_event(message("ok"))
        assert not observed
    assert observed == [("ok", 1)]


def test_blocking_observer_does_not_hold_db_scope_or_model_slot(make):
    from wechat_agent.core.hooks import SessionHooks
    entered, release = threading.Event(), threading.Event()

    def wait(event):
        if event.event_id == "first":
            entered.set()
            release.wait(5)

    rt = make(hooks=SessionHooks(after_turn_commit=(wait,)))
    rt._turn_slots = threading.BoundedSemaphore(1)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(rt.handle_event, message("first"))
        try:
            assert entered.wait(2)
            assert rt.poll_next_outbound(0)
            second = pool.submit(rt.handle_event, message("second", "另一个问题"))
            assert second.result(timeout=2).outbound_ids
        finally:
            release.set()
        assert first.result(timeout=2).outbound_ids
    assert rt.wait_for_inflight(0)


def test_failed_outer_transaction_does_not_prime_repeat_detector(make):
    rt = make()
    with pytest.raises(ValueError):
        with rt.db.transaction():
            rt.handle_event(message("a", "能看看这道题吗"))
            raise ValueError("aborted")
    rt.handle_event(message("b", "能看看这道题吗"))
    assert not rt.lesson_store.list_feedback()
    rt.handle_event(message("c", "能看看这道题吗"))
    assert [x["signal_kind"] for x in rt.lesson_store.list_feedback()] == ["rapid_repeat_followup"]


def test_feedback_disabled_or_capture_failure_preserves_reply(make):
    from wechat_agent.core.hooks import SessionHooks
    for enabled in (False, True):
        rt = make(hooks=SessionHooks(collect_feedback=enabled))
        rt.feedback_tracker.capture = Mock(side_effect=fail)
        result = rt.handle_event(message("correction", "你别记这个"))
        assert rt.feedback_tracker.capture.called is enabled
        assert rt.poll_next_outbound(0)["id"] == result.outbound_ids[0]
        assert rt.wait_for_inflight(0) and not rt.lesson_store.list_feedback()


def test_multiple_bubbles_emit_one_logical_turn_and_no_command(make):
    from wechat_agent.core.hooks import SessionHooks
    turns, commands = [], []
    rt = make(hooks=SessionHooks(after_turn_commit=(turns.append,), after_command_commit=(commands.append,)))
    rt.set_group_enabled("g@chatroom", True)
    rt.provider.chat.return_value = LLMResponse(
        content="今天下午的会议改到三点了。记得提前十分钟到会议室准备材料！另外把上周的进度报告也带上。")
    result = rt.handle_event(message("group", "下午开会吗", group=True))
    assert len(result.outbound_ids) == 3 and not commands
    assert len(turns) == 1 and turns[0].outbound_ids == result.outbound_ids


def test_backfill_cannot_reset_a_live_chime_or_pending_probe(make):
    from dataclasses import replace

    rt = make()
    rt.set_group_enabled("g@chatroom", True)
    rt.config = replace(rt.config, stale_event_s=60)
    rt.heartflow.note_direct = Mock(wraps=rt.heartflow.note_direct)
    result = rt.handle_event(replace(message("old", group=True), source_time=1.0))
    assert result.reason == "stale_backlog_skipped"
    rt.heartflow.note_direct.assert_not_called()
    assert rt.handle_event(message("new", group=True)).outbound_ids
    rt.heartflow.note_direct.assert_called_once()


@pytest.mark.parametrize("enabled", [True, False])
def test_route_feedback_is_optional_and_failing_detector_cannot_block_reply(make, monkeypatch, enabled):
    from wechat_agent.core.hooks import SessionHooks
    from wechat_agent.rsi import lessons

    rt = make(hooks=SessionHooks(collect_feedback=enabled))
    rt.set_group_enabled("g@chatroom", True)
    detector = Mock(side_effect=fail)
    monkeypatch.setattr(lessons, "detect_feature_request", detector)
    assert rt.handle_event(message("group", "建议增加更多图表", group=True)).outbound_ids
    assert detector.call_count == int(enabled)
