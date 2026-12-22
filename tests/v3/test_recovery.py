import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest

from evals.v3.scenarios import MONDAY, MONTHLY
from wechat_agent.v3.app import Message, Scope
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.scheduling.calendar import stamp

from .support import ALICE, ANALYSIS, MONTH, ROOM, ask, bind, deliver, failed_delivery


def count(app, table):
    assert table in {"jobs", "runs", "outbox", "events", "reports", "receipts", "attempts"}
    with app.store.read() as db:
        return db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_rollback_when_confirm_cannot_be_enqueued(rig):
    with rig.app.store.write() as db:
        db.execute("CREATE TRIGGER stop_enqueue BEFORE INSERT ON outbox BEGIN SELECT raise(ABORT,'stop'); END")
    ask(rig, "m", MONTHLY, MONTH)
    assert not rig.app.jobs(ROOM, ALICE)
    assert count(rig.app, "outbox") == 0
    with rig.app.store.write() as db:
        db.execute("DROP TRIGGER stop_enqueue")
    rig.now[0] += 2_000
    assert rig.app.work_one()
    assert len(rig.app.jobs(ROOM, ALICE)) == 1
    assert count(rig.app, "outbox") == 1
    assert not rig.model.calls


def test_same_key_duplicate_or_changed_content(rig):
    msg = Message("a", ALICE, MONTHLY, rig.now[0], True)
    assert rig.app.receive(ROOM, msg) == rig.app.receive(ROOM, msg)
    with pytest.raises(Rejected, match="source_conflict"):
        rig.app.receive(ROOM, Message("a", ALICE, "different", msg.at, True))
    assert count(rig.app, "runs") == 1
    assert rig.app.receive(ROOM, Message("b", ALICE, MONTHLY, msg.at, True))
    assert count(rig.app, "runs") == 2


def test_two_instances_only_one_due_notice(rig):
    ask(rig, "m", MONTHLY, MONTH)
    deliver(rig)
    rig.now[0] = rig.app.jobs(ROOM, ALICE)[0].next_at
    other = rig.reopen()
    barrier = Barrier(2)

    def register(a):
        barrier.wait(timeout=3)
        return a.register_due()

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(register, (other, rig.app))) == [0, 1]
    assert count(rig.app, "outbox") == 2
    assert "发月报" in deliver(rig).text
    assert other.delivery.claim(ROOM, "desk") is None


def test_reclaimed_worker_cannot_commit_when_returning_late(rig):
    app = rig.app
    second = rig.reopen()
    entered, release = Event(), Event()

    def slow():
        entered.set()
        assert release.wait(5)
        return dict(MONTH, text="旧结果")

    rig.model.replies.append(slow)
    bind(second, ROOM, ALICE, "a", MONTH)
    first = app.receive(ROOM, Message("a", ALICE, MONTHLY, rig.now[0], True))
    with ThreadPoolExecutor(1) as pool:
        work = pool.submit(app.work_one)
        try:
            assert entered.wait(3)
            rig.now[0] += 121_000
            assert second.work_one() == first
        finally:
            release.set()
        assert work.result(timeout=3) == first
    job, = app.jobs(ROOM, ALICE)
    assert job.text == "发月报" and count(app, "outbox") == 1


def test_authorization_is_rechecked_after_model_and_before_begin(rig):
    def revoke():
        rig.app.grant(ROOM, ALICE, set(), denied={"schedule.repeat"})
        return MONTH

    ask(rig, "m", MONTHLY, revoke)
    assert not rig.app.jobs(ROOM, ALICE)
    assert rig.app.delivery.claim(ROOM, "desk") is None
    rig.app.grant(ROOM, ALICE, {"schedule.repeat"}, denied=set())
    ask(rig, "b", MONTHLY, MONTH)
    row = rig.app.delivery.claim(ROOM, "desk")
    rig.app.grant(ROOM, ALICE, set(), denied={"schedule.repeat"})
    assert not rig.app.delivery.begin(ROOM, "desk", row.attempt)
    rig.now[0] = rig.app.jobs(ROOM, ALICE)[0].next_at
    assert rig.app.register_due() == 0
    assert rig.app.delivery.claim(ROOM, "desk") is None


def test_delivery_attempt_must_match_scope_device_and_phase(rig):
    ask(rig, "m", MONTHLY, MONTH)
    dl = rig.app.delivery
    for _ in range(8):
        assert dl.claim(ROOM, "offline", ready=False) is None
    pkt = dl.claim(ROOM, "desk")
    assert pkt.number == 1
    with pytest.raises(Rejected):
        dl.receipt(ROOM, "desk", pkt.attempt, "confirmed")
    with pytest.raises(Rejected):
        dl.begin(ROOM, "other", pkt.attempt)
    assert dl.begin(ROOM, "desk", pkt.attempt)
    assert not dl.begin(ROOM, "desk", pkt.attempt)
    assert dl.receipt(ROOM, "desk", pkt.attempt, "failed") == "uncertain"
    assert dl.claim(ROOM, "desk") is None
    with pytest.raises(Rejected):
        dl.receipt(Scope("other", "group", ROOM.peer), "desk", pkt.attempt, "confirmed")
    for _ in range(2):
        assert dl.receipt(ROOM, "desk", pkt.attempt, "confirmed") == "confirmed"
    assert count(rig.app, "receipts") == 2


def test_backfill_and_bot_never_schedule_even_with_direct_flag(rig):
    rig.app.backfill(ROOM, [Message("m", ALICE, MONTHLY, rig.now[0], True)])
    for kind in ("bot", "system", "card"):
        assert rig.app.receive(ROOM, Message(kind, ALICE, MONTHLY, rig.now[0], True, kind=kind)) is None
    assert rig.app.work_one() is None and not rig.model.calls


def test_analysis_checkpoint_is_not_rebilled_after_render_crash(rig):
    class Crash(BaseException):
        pass

    def crash(*args):
        raise Crash()

    rig.app.renderer = crash
    rig.app.backfill(ROOM, [Message("source", ALICE, "校对完成", stamp(MONDAY))])
    run = rig.app.receive(ROOM, Message("r", ALICE, "上周群报", rig.now[0], True))
    bind(rig.app, ROOM, ALICE, "r", {"action": "report", "period": "previous_week", "format": "image"})
    rig.model.replies.extend([ANALYSIS])
    with pytest.raises(Crash):
        rig.app.work_one()
    assert rig.app.report(ROOM, run) is None
    assert count(rig.app, "outbox") == 0
    rig.app.close()
    rig.now[0] += 121_000
    rig.app = rig.reopen()
    rig.app.backfill(ROOM, [Message("late", ALICE, "迟到", stamp(MONDAY))])
    assert rig.app.work_one() == run
    assert len(rig.model.calls) == 1
    assert rig.app.report(ROOM, run)["total"] == 1
    assert count(rig.app, "outbox") == 1


def test_exclusion_fences_queued_report_and_cached_render(rig):
    rig.app.backfill(ROOM, [Message("source", ALICE, "校对完成", stamp(MONDAY))])
    run = rig.app.receive(ROOM, Message("r", ALICE, "上周群报", rig.now[0], True))
    bind(rig.app, ROOM, ALICE, "r", {"action": "report", "period": "previous_week"})
    rig.model.replies.extend([ANALYSIS])
    assert rig.app.work_one() == run
    assert rig.app.report(ROOM, run)
    rig.app.exclude(ROOM, "source")
    assert rig.app.report(ROOM, run) is None
    assert rig.app.delivery.claim(ROOM, "desk") is None
    ask(rig, "again", "做成长图", {"action": "render"})
    failed_delivery(rig, "no_report")


def test_no_implicit_foreign_db_upgrade(tmp_path):
    from wechat_agent.v3.persistence.storage import Store
    path = tmp_path / "v3.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE legacy(id)")
    with pytest.raises(Rejected):
        Store(tmp_path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [("legacy",)]


def test_generation_recovery_budget_includes_abandoned_claims(rig):
    from wechat_agent.v3.persistence.runtime import claim_run

    key = rig.app.receive(ROOM, Message("in", ALICE, MONTHLY, rig.now[0], True))
    for i in range(1, 4):
        with rig.app.store.write() as db:
            row = claim_run(db, rig.now[0])
            assert row["attempts"] == i and row["id"] == key
            # Simulate an early lease revocation without extending the request deadline.
            db.execute("UPDATE runs SET until_ms=? WHERE id=?", (rig.now[0], key))
        rig.now[0] += 1
    for _ in range(5):
        assert rig.app.work_one() is None
    record = rig.app.status(ROOM, ALICE, key)
    assert record["attempts"] == 3 and record["reason"] == "attempt_limit" and record["state"] == "failed"
    assert not rig.model.calls and not rig.app.jobs(ROOM, ALICE)


@pytest.mark.parametrize("status", ["uncertain", "before_submit"])
def test_negative_receipt_after_begin_cannot_authorize_a_second_submission(rig, status):
    ask(rig, "m", MONTHLY, MONTH)
    packet = deliver(rig, status=status)
    delivery = rig.app.delivery
    assert delivery.receipt(ROOM, "desk", packet.attempt, "before_submit") == "uncertain"
    rig.now[0] += 10000
    assert not delivery.claim(ROOM, "desk")
    assert delivery.receipt(ROOM, "desk", packet.attempt, "confirmed") == "confirmed"


def test_proven_preflight_failure_can_retry_without_begin(rig):
    ask(rig, "m", MONTHLY, MONTH)
    dl = rig.app.delivery
    packet = dl.claim(ROOM, "desk")
    assert dl.receipt(ROOM, "desk", packet.attempt, "before_submit") == "pending"
    assert not dl.begin(ROOM, "desk", packet.attempt)
    rig.now[0] += 2000
    fresh = deliver(rig)
    assert fresh.number == 2 and fresh.item == packet.item
