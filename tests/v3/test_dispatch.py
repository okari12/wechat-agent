from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from wechat_agent.v3.app import Message, Scope
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.persistence.runtime import check_lease, claim_run, finish_run
from wechat_agent.v3.service import workers

from .support import ALICE, ROOM, deliver


def enqueue(trial, key, room=ROOM, actor=ALICE):
    if room != ROOM:
        trial.app.configure(room, enabled=True)
    return trial.app.receive(
        room, Message(key, actor, "帮我核对一下周末的活动安排 " + key, trial.now[0], True)
    )


@pytest.mark.parametrize("lane", ["share", None])
def test_older_wakeup_waits_for_newer_chat_across_connections(trial, lane):
    now = trial.now[0]
    old = enqueue(trial, "old")
    new = enqueue(trial, "new")
    other = trial.reopen()
    with trial.app.store.write() as db:
        first = claim_run(db, now)
        assert first["id"] == old
        db.execute("UPDATE read_runs SET lane='share' WHERE run=?", (old,))
        finish_run(db, first, "queued", "waiting_read", now)
        db.execute("UPDATE runs SET ready=? WHERE id=?", (now + 5000, old))
        second = claim_run(db, now, lane="chat")
        assert second["id"] == new
    with other.store.write() as db:
        assert claim_run(db, now + 5000, lane=lane) is None
        finish_run(db, second, "committed", "answer", now + 5001)
        resumed = claim_run(db, now + 5001, lane=lane)
        assert resumed["id"] == old and resumed["attempts"] == 1
        assert resumed["deadline"] == first["deadline"]
    assert other.status(ROOM, ALICE, old)["timings_ms"]["suspended"] == 5001


def test_fourth_turn_favors_oldest_despite_new_rooms(trial):
    now = trial.now[0]
    first = enqueue(trial, "first")
    older = enqueue(trial, "older", actor="dan")
    with trial.app.store.write() as db:
        run = claim_run(db, now)
        assert run["id"] == first
        assert claim_run(db, now, lane="chat") is None
        finish_run(db, run, "committed", "answer", now)
    trial.now[0] += 1
    fresh = [enqueue(trial, f"msg{i}", Scope("account", "group", f"room{i}")) for i in range(8)]
    with trial.reopen().store.write() as db:
        assert [claim_run(db, now + 1, lane=l)["id"] for l in ("chat", None, "chat")] == fresh[:2] + [older]


def test_expired_turn_replaced_and_cancellation_releases_slot(trial):
    now = trial.now[0]
    first = enqueue(trial, "first")
    second = enqueue(trial, "second", actor="dan")
    with trial.app.store.write() as db:
        old = claim_run(db, now, lane="chat")
    with trial.reopen().store.write() as db:
        assert claim_run(db, now) is None
        later = old["until_ms"]
        renewed = claim_run(db, later)
        assert renewed["id"] == first and renewed["lease"] != old["lease"]
        with pytest.raises(Rejected, match="lease_lost"):
            check_lease(db, old, later)
        finish_run(db, renewed, "cancelled", "user_cancelled", later)
        assert claim_run(db, later)["id"] == second


def test_chat_workers_enter_two_models_concurrently(trial):
    rendezvous = Barrier(3, timeout=4)

    def respond():
        rendezvous.wait()
        return "活动待核对"

    trial.model.replies.extend([respond, respond])
    rooms = [ROOM, Scope("account", "group", "second")]
    runs = [enqueue(trial, "question", room) for room in rooms]
    with workers(trial.app, None, interval=0.02):
        rendezvous.wait()
    for room, run in zip(rooms, runs):
        assert trial.app.status(room, ALICE, run)["state"] == "committed"


def test_manual_claim_uses_real_lane_and_rollback_does_not_advance_clock(trial):
    now = trial.now[0]
    chat = enqueue(trial, "chat")
    share = enqueue(trial, "share", actor="dan")
    later = enqueue(trial, "later", actor="joe")
    with trial.app.store.write() as db:
        db.execute("UPDATE read_runs SET lane='share' WHERE run=?", (share,))
        db.execute("UPDATE read_runs SET lane='share' WHERE run=?", (later,))
    with pytest.raises(RuntimeError, match="rollback"), trial.app.store.write() as db:
        assert claim_run(db, now)["id"] == chat
        raise RuntimeError("rollback")
    with trial.app.store.write() as db:
        assert claim_run(db, now)["id"] == chat
        active = claim_run(db, now)
        assert active["id"] == share
        assert claim_run(db, now, lane="share") is None
        assert claim_run(db, now) is None
        assert dict(db.execute("SELECT lane,tick FROM dispatch_turn")) == {"chat": 1, "share": 1}
        finish_run(db, active, "committed", "answer", now)
        assert claim_run(db, now, lane="share")["id"] == later


def test_status_distinguishes_dispatch_model_and_receipt_delays(trial):
    def respond():
        trial.now[0] += 120
        return "活动待核对"

    trial.model.replies.append(respond)
    run = enqueue(trial, "hi")
    trial.now[0] += 30
    assert trial.app.work_one() == run
    expected = {"queue": 30, "model": 120, "claim_to_first_response": 120, "claim_to_commit": 120}
    assert trial.app.status(ROOM, ALICE, run)["timings_ms"] == expected
    trial.now[0] += 70
    deliver(trial)
    assert trial.app.status(ROOM, ALICE, run)["timings_ms"] == dict(expected, delivery=70)


def test_two_writers_cannot_claim_the_same_group_slot(trial):
    first = enqueue(trial, "one")
    enqueue(trial, "two", actor="dan")
    other = trial.reopen()
    ready = Barrier(2, timeout=4)

    def claim(app):
        ready.wait()
        with app.store.write() as db:
            run = claim_run(db, trial.now[0], lane="chat")
            return run and run["id"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, [trial.app, other]))
    assert set(results) == {first, None}


def test_latency_summary_excludes_missing_stages_and_legacy_statuses():
    from wechat_agent.v3.activity.dispatch import summarize

    statuses = [{"timings_ms": {"queue": n}} for n in range(20, 0, -1)]
    statuses.extend([{}, {"timings_ms": {"delivery": 0}}])
    assert summarize(statuses) == {
        "queue": {"count": 20, "p50": 10, "p95": 19, "max": 20},
        "delivery": {"count": 1, "p50": 0, "p95": 0, "max": 0},
    }


@pytest.mark.parametrize("lane", ["chat", "share"])
def test_one_slot_waits_before_claim_or_billing_and_persists_results(trial, lane, monkeypatch):
    from threading import Event

    from wechat_agent.v3 import service

    room = Scope("account", "group", "elsewhere")
    entered, release, completed = Event(), Event(), Event()
    slots = service._Permits(1)
    monkeypatch.setattr(service, "_Permits", lambda capacity: slots if capacity == 1 else None)

    def blocked():
        entered.set()
        assert release.wait(6)
        return "第一群答复"

    def second():
        completed.set()
        return "另一群答复"

    trial.model.replies.extend([blocked, second])
    first = enqueue(trial, "first")
    other = enqueue(trial, "other", room)
    with workers(trial.app, None, connection_limit=1, interval=0.01):
        try:
            assert entered.wait(3)
            with slots.changed:
                assert slots.changed.wait_for(lambda: len(slots.queue) == 2, timeout=2)
            with trial.app.store.write() as db:
                db.execute("UPDATE read_runs SET lane=? WHERE run=?", (lane, other))
                assert not db.execute("SELECT 1 FROM pending_exchanges WHERE run=?", (other,)).fetchone()
            before = trial.app.status(room, ALICE, other)
            assert before["state"] == "queued" and before["attempts"] == before["model_calls"] == 0
            trial.now[0] += 120
        finally:
            release.set()
        assert completed.wait(3)
    reopened = trial.reopen()
    with reopened.store.read() as db:
        assert db.execute("SELECT lane FROM dispatch_turn WHERE run=?", (other,)).fetchone()[0] == lane
    assert reopened.status(ROOM, ALICE, first)["state"] == "committed"
    info = reopened.status(room, ALICE, other)
    assert info["state"] == "committed" and info["model_calls"] == 1
    assert info["timings_ms"]["connection_wait"] == 120
    assert len(trial.model.calls) == 2


def test_reduced_pool_keeps_a_share_worker(trial, monkeypatch):
    from threading import current_thread

    active = Barrier(3, timeout=4)
    lanes = {}

    def work_one(*, lane):
        name = current_thread().name
        if name not in lanes:
            lanes[name] = lane
            active.wait()

    monkeypatch.setattr(trial.app, "work_one", work_one)
    with workers(trial.app, None, chat_workers=1):
        active.wait()
    assert sorted(lanes.values()) == ["chat", "share"]


@pytest.mark.parametrize("options", [{"chat_workers": 0}, {"connection_limit": -1}])
def test_invalid_pool_limits_fail_before_starting(trial, options):
    with pytest.raises(ValueError), workers(trial.app, None, **options):
        pytest.fail("invalid configuration started workers")
