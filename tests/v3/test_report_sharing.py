"""Two active workers, two requesters and a single checked group delivery."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

import pytest

from wechat_agent.v3.app import Message

from .native_support import tools
from .support import ALICE, ANALYSIS, ROOM, bind, deliver

FORM = tools(("form", "group_report", {"period": "today", "format": "text"}))
ASK = "总结今天的群聊"
ANALYZE = json.dumps(ANALYSIS)


def setup(r):
    r.app.native_read = replace(r.app.native_read, actions=True)
    for actor in (ALICE, "bob"):
        r.app.grant(ROOM, actor, {"history.read"})
    r.app.backfill(ROOM, [Message("news", "lucy", "周四验收", r.now[0] - 1000, author="小张")])


def ask(r, actor, key):
    return r.app.receive(ROOM, Message(key, actor, ASK, r.now[0], True))


def other_lane(r, run):
    # Concurrent workers in one room must be in separate lanes.
    with r.app.store.write() as db:
        db.execute("UPDATE read_runs SET lane='share' WHERE run=?", (run,))


@pytest.mark.parametrize("mode", ["normal", "restart", "cancel-leader", "cancel-waiter", "cancel-both"])
def test_concurrent_report_workers_reuse_or_recover_one_request(trial, mode):
    r = trial
    setup(r)
    entered, release = Event(), Event()

    def analyze():
        entered.set()
        assert release.wait(6)
        return ANALYZE

    one = ask(r, ALICE, "first")
    two = ask(r, "bob", "second")
    other_lane(r, two)
    r.model.replies = [FORM, "好的", analyze, FORM, "好的"]
    with ThreadPoolExecutor(max_workers=2) as workers:
        leader = workers.submit(r.app.work_one)
        try:
            assert entered.wait(3)
            assert workers.submit(r.app.work_one, lane="share").result(timeout=3) == two
            assert r.app.status(ROOM, "bob", two)["reason"] == "waiting_group"
            assert not r.app.delivery.claim(ROOM, "desk")
            if mode == "cancel-leader":
                assert r.app.cancel(ROOM, ALICE, one)
                r.model.replies = [ANALYZE]
            if mode == "cancel-waiter":
                assert r.app.cancel(ROOM, "bob", two)
        finally:
            release.set()
        assert leader.result(timeout=3) == one
    if mode == "cancel-both":
        assert r.app.cancel(ROOM, ALICE, one)
        assert r.app.cancel(ROOM, "bob", two)
        assert not r.app.delivery.claim(ROOM, "desk")
        assert r.app.report(ROOM, one) is None
        return
    if mode == "restart":
        profile = r.app.native_read
        r.app.close()
        r.app = r.reopen(profile)
    if mode != "cancel-waiter":
        assert r.app.work_one() == two
    assert not r.app.work_one()
    deliver(r)
    assert not r.app.delivery.claim(ROOM, "desk")
    with r.app.store.read() as db:
        assert db.execute("SELECT count(*) FROM reports").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM outbox").fetchone()[0] == 1
    assert len(r.model.calls) == (6 if mode == "cancel-leader" else 5)
    for actor, rid, cancelled in (
        (ALICE, one, mode == "cancel-leader"),
        ("bob", two, mode == "cancel-waiter"),
    ):
        status = r.app.status(ROOM, actor, rid)
        if cancelled:
            assert status["state"] == "cancelled"
        else:
            assert status["delivery"] == ["confirmed"] and r.app.report(ROOM, rid)["total"] == 1


@pytest.mark.parametrize("mode", ["one", "both", "new_decision", "expired", "grant"])
def test_detach_and_conservative_snapshot_sharing(trial, mode):
    r = trial
    setup(r)
    r.model.replies = [FORM, "好", ANALYZE, FORM, "好", ANALYZE]
    one = ask(r, ALICE, "first")
    assert r.app.work_one() == one
    if mode == "new_decision":
        r.app.receive(ROOM, Message("new", "lucy", "确认周五验收", r.now[0]))
    if mode == "grant":
        r.app.grant(ROOM, "bob", {"history.read", "chat.mention"})
    r.now[0] += 6000 if mode == "expired" else 2
    two = ask(r, "bob", "second")
    assert r.app.work_one() == two
    if mode in ("one", "both"):
        assert r.app.cancel(ROOM, ALICE, one)
        assert not r.app.cancel(ROOM, ALICE, one)
        assert r.app.status(ROOM, ALICE, one)["delivery"] == ["cancelled"]
        if mode == "both":
            assert r.app.cancel(ROOM, "bob", two)
            assert not r.app.delivery.claim(ROOM, "desk")
        else:
            deliver(r)
            assert r.app.status(ROOM, "bob", two)["outcome"] == "confirmed"
        assert len(r.model.calls) == 5
    else:
        assert len(r.model.calls) == 6
        assert r.app.report(ROOM, two)["total"] == (2 if mode == "new_decision" else 1)
        deliver(r)
        deliver(r)


def test_follow_up_on_shared_report_waits_for_actual_receipt(trial):
    r = trial
    setup(r)
    r.model.replies = [FORM, "好", ANALYZE, FORM, "好"]
    one = ask(r, ALICE, "first")
    assert r.app.work_one() == one
    two = ask(r, "bob", "second")
    assert r.app.work_one() == two
    # Existing report-rendering skill uses the same association as the native request.
    r.app.native_read = None
    bind(r.app, ROOM, "bob", "again", {"action": "render"})
    r.now[0] += 1000
    child = r.app.receive(ROOM, Message("again", "bob", "刚才那份再画一张", r.now[0], True))
    assert r.app.work_one() == child
    assert r.app.status(ROOM, "bob", child)["reason"] == "waiting_report"
    assert r.app.cancel(ROOM, ALICE, one)
    deliver(r)
    assert r.app.work_one() == child
    assert r.app.status(ROOM, "bob", child)["parent"] == two
    assert r.app.report(ROOM, child) == r.app.report(ROOM, two)
    assert not r.app.report(ROOM, one)


def test_leader_amends_report_then_cancels_without_losing_other_request(trial):
    r = trial
    setup(r)
    entered, release = Event(), Event()

    def held():
        entered.set()
        assert release.wait(6)
        return ANALYZE

    one = ask(r, ALICE, "first")
    two = ask(r, "bob", "second")
    other_lane(r, two)
    r.model.replies = [FORM, "好的", held, FORM, "好的"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        leader = pool.submit(r.app.work_one)
        try:
            assert entered.wait(3)
            assert pool.submit(r.app.work_one, lane="share").result(timeout=3) == two
            assert r.app.status(ROOM, "bob", two)["reason"] == "waiting_group"
            assert r.app.amend(ROOM, one, 1, Message("instead", ALICE, "总结昨天的群聊", r.now[0], True)) == 2
            with r.app.store.write() as db:
                assert not db.execute("SELECT 1 FROM report_requests WHERE leader=?", (one,)).fetchone()
                assert db.execute("SELECT ready FROM runs WHERE id=?", (two,)).fetchone()[0] == 0
                # Allow the revised request to win the lease before its old waiter.
                db.execute("UPDATE runs SET ready=? WHERE id=?", (r.now[0] + 10, two))
        finally:
            release.set()
        assert leader.result(timeout=4) == one
    r.model.replies = [
        tools(("new", "group_report", {"period": "yesterday", "format": "text"})),
        "好",
        ANALYZE,
    ]
    assert r.app.work_one() == one
    assert r.app.report(ROOM, one)["period"] == "yesterday"
    assert r.app.cancel(ROOM, ALICE, one)
    assert not r.app.delivery.claim(ROOM, "desk")
    r.now[0] += 20
    r.model.replies = [ANALYZE]
    assert r.app.work_one() == two
    assert r.app.report(ROOM, two)["period"] == "today"
    deliver(r)
    assert r.app.status(ROOM, "bob", two)["delivery"] == ["confirmed"]
    assert r.app.status(ROOM, ALICE, one)["delivery"] == ["cancelled"]
