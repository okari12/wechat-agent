"""Long-task checks use the real SQLite queue, clock injection and synthetic tool endpoints."""

from dataclasses import replace

import pytest

from wechat_agent.v3.contracts import Message, Rejected
from wechat_agent.v3.persistence.runtime import (
    NATIVE_LEASE_MS,
    claim_run,
    read_deadline,
    renew_step,
)

from .native_support import ARTICLE, LINK, receive, tools
from .support import ALICE, ROOM, deliver

OTHER = "https://elsewhere.example.net/b"
REQUEST = f"帮我核对这两篇 {LINK} {OTHER}"
B = replace(ARTICLE, url=OTHER, text="乙文周六")
LATER = replace(B, status="restricted", text="", safe_code="rate_limited")
PAIR = tools(("a", "web_fetch", {"target": "link1"}), ("b", "web_fetch", {"target": "link2"}))
def row(r, rid):
    with r.app.store.read() as db:
        return dict(db.execute(
            "SELECT r.*,w.phase,w.cutoff,w.stage,n.tools,n.started,n.checkpoint "
            "FROM runs r JOIN read_runs n ON r.s=n.s AND r.id=n.run LEFT JOIN task_work w USING(s,run) "
            "WHERE r.s=? AND r.id=?", (ROOM.key, rid),
        ).fetchone())


def packets(r, rid):
    with r.app.store.read() as db:
        return [dict(v) for v in db.execute("SELECT * FROM outbox WHERE run=? ORDER BY part", (rid,))]


def handoff(r, actor=ALICE, key="request"):
    r.model.replies.append(PAIR)
    rid = r.app.receive(ROOM, Message(key, actor, REQUEST, r.now[0], True))
    assert r.app.work_one(lane="chat") == rid
    return rid


def parked(r):
    rid = handoff(r)
    r.web.pages += [ARTICLE, LATER]
    assert r.app.work_one(lane="share") == rid
    state = row(r, rid)
    assert (state["phase"], state["stage"], state["state"]) == ("held", "material", "queued")
    assert state["checkpoint"] and state["tools"] == 2
    return rid


def test_cutoff_includes_initial_queue_renew_restart_and_revision(trial):
    start = trial.now[0]
    trial.model.replies = [PAIR]
    rid = receive(trial, REQUEST)
    trial.now[0] += 23_000
    assert trial.app.work_one(lane="chat") == rid
    assert row(trial, rid)["deadline"] == start + 300_000
    with trial.app.store.write() as db:
        lease = claim_run(db, trial.now[0])
        assert lease["until_ms"] == trial.now[0] + NATIVE_LEASE_MS
        for _ in range(3):
            trial.now[0] += 40_000
            updated = renew_step(db, lease, trial.now[0])
            assert updated["until_ms"] == trial.now[0] + 45_000
            assert read_deadline(lease) == start + 300_000
    trial.app.close()
    trial.app = trial.reopen()
    trial.now[0] += NATIVE_LEASE_MS
    with trial.app.store.write() as db:
        second = claim_run(db, trial.now[0])
        assert second["id"] == rid and second["read"]["checkpoint"]
        assert second["read"]["tools"] == 2 and read_deadline(second) == start + 300_000
        with pytest.raises(Rejected, match="lease_lost"):
            renew_step(db, lease, trial.now[0])
    assert trial.app.amend(ROOM, rid, 1, Message("edit", ALICE, "改成只查第一篇", trial.now[0], True)) == 2
    state = row(trial, rid)
    assert state["phase"] == "held" and state["deadline"] == state["cutoff"] == start + 300_000
    assert state["tools"] == 2 and state["checkpoint"] is None
    trial.now[0] = start + 300_000
    assert not trial.app.work_one()
    assert row(trial, rid)["state"] == "expired" and row(trial, rid)["phase"] == "done"
    assert not trial.web.calls


def test_slots_across_workers_keep_chat_lane_free_and_waiting_costs_time(trial):
    trial.app.grant(ROOM, "bob", {"history.read", "links.read", "web.search"})
    first = parked(trial)
    trial.now[0] += 1_000
    other = trial.reopen()
    second = handoff(trial, "bob", "two")
    assert row(trial, second)["phase"] == "waiting"
    assert not other.work_one(lane="share") and len(trial.web.calls) == 2
    chat = other.receive(ROOM, Message("hello", "cindy", "你好呀", trial.now[0], True))
    trial.model.replies.append("你好呀！")
    assert other.work_one(lane="chat") == chat
    assert "你好" in deliver(trial).text
    trial.now[0] += 20_000
    assert trial.app.cancel(ROOM, ALICE, first)
    with other.store.write() as db:
        claimed = claim_run(db, trial.now[0], lane="share")
        assert claimed["id"] == second and claimed["read"]["heavy"]
        assert read_deadline(claimed) - trial.now[0] == 280_000
    assert row(trial, first)["phase"] == "done" and row(trial, second)["phase"] == "held"


def test_stop_is_an_immediate_fence_for_execution(trial):
    rid = parked(trial)
    d = trial.app.delivery
    control = receive(trial, "停一下", "halt", reply_to="request")
    assert trial.app.status(ROOM, ALICE, control)["parent"] == rid
    assert row(trial, rid)["state"] == "cancelled" and not row(trial, rid)["checkpoint"]
    assert "停止" in deliver(trial).text
    trial.now[0] += 17_000
    assert not trial.app.work_one() and not d.claim(ROOM, "desk")
    assert len(trial.web.calls) == 2 and not packets(trial, rid)
    assert len(trial.model.calls) == 1


def test_unknown_second_request_not_reissued_after_worker_lost(trial):
    class WorkerLost(BaseException):
        pass

    def lost():
        raise WorkerLost()

    r = trial
    rid = handoff(r)
    r.web.pages += [ARTICLE, lost]
    with pytest.raises(WorkerLost):
        r.app.work_one(lane="share")
    r.app.close()
    r.app = r.reopen()
    r.now[0] += 2 * NATIVE_LEASE_MS + 1
    r.model.replies += ["第一篇说周五。"]
    assert r.app.work_one(lane="share") == rid
    assert "result_unknown" in str(r.model.calls[-1]) and len(r.web.calls) == 2
    assert row(r, rid)["phase"] == "done"


def test_concurrent_recovery_does_not_publish_unfinished_work(trial):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    r = trial
    rid = parked(r)
    other = r.reopen()
    both = Barrier(2, timeout=3)
    r.now[0] += 11_000

    def issue(app):
        both.wait()
        with app.store.write() as db:
            app.delivery.recover(db, ROOM.key, r.now[0])

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(issue, (r.app, other)))
    assert not packets(r, rid)
    assert not other.delivery.claim(ROOM, "desk")
