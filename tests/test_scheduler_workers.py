"""Real SQLite ticks with synthetic rooms and providers held by events."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from test_phase2_tools import _make_rt
from wechat_agent.core.scheduler import claim_due_digests


@pytest.fixture
def runtime(tmp_path):
    rt, _ = _make_rt(tmp_path)
    yield rt
    assert rt.drain(2)
    rt.db.close()


def schedule_room(rt, name):
    room = name + "@chatroom"
    rt.set_group_enabled(room, True)
    with rt.db.transaction() as conn:
        conn.execute("INSERT INTO group_settings(scope_id,conversation_id,digest_time,updated_at) "
                     "VALUES (?,?,'00:00',1)", ("group:" + room, room))
    return room


def insert_due(rt):
    with rt.db.transaction() as conn:
        conn.execute("INSERT INTO reminders(scope_id,conversation_id,creator_id,content,trigger_at,"
                     "created_at,updated_at) VALUES('dm:peer','peer','peer','交月报',1,1,1)")


@pytest.mark.parametrize("task", ["digest", "diagnosis"])
def test_reminder_tick_does_not_wait_for_model(runtime, task):
    rt = runtime
    sched = rt.scheduler
    started, release = Event(), Event()
    calls = []

    def slow(*args):
        calls.append(args)
        started.set()
        release.wait(5)

    if task == "digest":
        schedule_room(rt, "slow")
        sched._on_digest_due = slow
    else:
        sched._on_diagnosis_due = slow
        sched._diagnosis_interval_s = 1
        sched._last_diagnosis_ts = 0

    with ThreadPoolExecutor(max_workers=1) as clock:
        try:
            first = clock.submit(sched.tick_once)
            assert started.wait(2)
            first.result(timeout=1)
            insert_due(rt)
            sched._last_diagnosis_ts = 0
            clock.submit(sched.tick_once).result(timeout=1)
            clock.submit(sched.tick_once).result(timeout=1)
            assert len(calls) == 1
            with rt.db.read() as conn:
                rows = conn.execute("SELECT text FROM outbound_commands WHERE kind='text'").fetchall()
                assert len(rows) == 1 and "交月报" in rows[0]["text"]
        finally:
            release.set()


def test_shutdown_leaves_unstarted_rooms_due_and_does_not_close_busy_db(runtime):
    rt = runtime
    sched = rt.scheduler
    rooms = {schedule_room(rt, name) for name in ("a", "b")}
    started, release = Event(), Event()
    running = []

    def slow(scope, room, date):
        running.append(room)
        started.set()
        release.wait(5)

    sched._on_digest_due = slow
    try:
        sched.tick_once()
        assert started.wait(2)
        sched.tick_once()
        with rt.db.read() as conn:
            assert conn.execute("SELECT COUNT(*) FROM group_settings WHERE digest_last_date!=''").fetchone()[0] == 1
        assert not rt.drain(0)
    finally:
        release.set()
    assert rt.drain(2)
    assert len(running) == 1
    assert {args[1] for args in claim_due_digests(rt.db)} == rooms - set(running)


def test_failed_digest_does_not_abort_next_group_or_log_content(runtime, capsys):
    rt = runtime
    rooms = {schedule_room(rt, name) for name in ("x", "y")}
    tried = []

    def deliver(scope, room, date):
        tried.append(room)
        if len(tried) == 1:
            raise RuntimeError("private sample")

    rt.scheduler._on_digest_due = deliver
    rt.scheduler.tick_once()
    assert rt.scheduler.wait_for_idle(2)
    assert set(tried) == rooms and len(tried) == 2
    assert not claim_due_digests(rt.db)
    assert "private sample" not in capsys.readouterr().out


def test_while_first_room_is_running_next_can_cancel_and_unlisted_is_untouched(runtime):
    rt = runtime
    first, cancelled, outside = (schedule_room(rt, name) for name in ("a", "b", "c"))
    sched = rt.scheduler
    sched.allowed_peers = frozenset({first, cancelled})
    calls = []

    def deliver(scope, room, date):
        calls.append(room)
        if room == first:
            with rt.db.transaction() as conn:
                conn.execute("UPDATE group_settings SET digest_time='' WHERE conversation_id=?", (cancelled,))

    sched._on_digest_due = deliver
    sched.tick_once()
    assert sched.wait_for_idle(2)
    assert calls == [first]
    assert [args[1] for args in claim_due_digests(rt.db)] == [outside]
    with rt.db.read() as conn:
        assert conn.execute("SELECT digest_last_date FROM group_settings WHERE conversation_id=?",
                            (cancelled,)).fetchone()[0] == ""


def test_live_ticker_keeps_waking_outbound_while_report_is_busy(runtime):
    rt = runtime
    schedule_room(rt, "busy")
    sched = rt.scheduler
    started, release, notified = Event(), Event(), Event()

    def slow(*args):
        started.set()
        release.wait(8)

    sched._on_digest_due = slow
    sched._on_outbound_added = notified.set
    sched._interval_s = 0.05
    sched.start()
    try:
        assert started.wait(2)
        insert_due(rt)
        assert notified.wait(2)
        assert not release.is_set()
    finally:
        release.set()
        sched.stop()
    insert_due(rt)
    sched.tick_once()
    with rt.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM outbound_commands").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM reminders WHERE status='active'").fetchone()[0] == 1
