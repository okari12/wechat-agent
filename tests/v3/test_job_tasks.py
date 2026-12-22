"""Offline checks of the durable handoff from a clock tick to native execution."""

import pytest

from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.persistence import runtime
from wechat_agent.v3.scheduling import job_tasks, jobs

from .support import ALICE, ROOM

CAPS = {"schedule.agent", "schedule.repeat", "history.read"}
MONDAY = {"kind": "weekly", "weekday": 1, "hour": 9}
ONCE = {"kind": "at", "after_minutes": 2}


def request(t, trigger=MONDAY):
    task = {"objective": "查上周 AI 新闻，选三条发本群", "connection": t.app.native_read.key}
    return {"action": "create", "trigger": trigger, "task": task}


def change(t, **args):
    with t.app.store.write() as db:
        return jobs.change(db, ROOM.key, ALICE, args, t.now[0])


def current(t):
    (job,) = t.app.jobs(ROOM, ALICE)
    return job


@pytest.fixture
def t(trial):
    trial.app.grant(ROOM, ALICE, CAPS)
    return trial


def test_clock_and_recovery_preserve_authorized_task_and_deadline(t):
    args = request(t)
    assert "委托执行" in change(t, **args)
    assert "委托执行" in change(t, action="list")
    assert not t.app.jobs(ROOM, "bob")
    with pytest.raises(Rejected, match="duplicate_job"):
        change(t, **args)
    job = current(t)
    assert job.format == "agent" and not job.period and not job.focus
    t.now[0] = job.next_at + 5000
    assert t.app.register_due() == 1
    assert t.app.register_due() == 0
    with t.app.store.write() as db:
        assert not db.execute("SELECT 1 FROM outbox").fetchone()
        run = runtime.claim_run(db, t.now[0])
        assert run["anchor"] == job.next_at and run["event"] is None
        assert job_tasks.load(db, run) == args["task"]
        for altered in ({"actor": "bob"}, {"job_rev": 99}, {"read": {"connection": "x"}}):
            with pytest.raises(Rejected):
                job_tasks.load(db, dict(run, **altered))
    t.app = t.reopen()
    t.now[0] += runtime.NATIVE_LEASE_MS
    with t.app.store.write() as db:
        retry = runtime.claim_run(db, t.now[0])
        assert retry["id"] == run["id"] and retry["lease"] != run["lease"]
        assert runtime.read_deadline(retry) == runtime.read_deadline(run)
        assert job_tasks.load(db, retry) == args["task"]
    assert not t.model.calls and not t.web.calls


@pytest.mark.parametrize("cap", ["schedule.agent", "schedule.repeat"])
def test_revoking_authority_pauses_and_blocks_resume(t, cap):
    change(t, **request(t))
    t.app.grant(ROOM, ALICE, CAPS - {cap}, denied={cap})
    assert current(t).state == "paused"
    with pytest.raises(Rejected):
        change(t, action="resume", ref=current(t).ref)
    t.app.grant(ROOM, ALICE, CAPS, denied=set())
    change(t, action="resume", ref=current(t).ref)
    assert current(t).state == "active"


@pytest.mark.parametrize(
    "corruption",
    ["UPDATE read_runs SET connection='changed'", "UPDATE jobs SET text='不同的 AI 新闻任务'", "DELETE FROM read_runs"],
)
def test_damaged_handoff_cannot_use_legacy_execution(t, corruption):
    change(t, **request(t))
    t.now[0] = current(t).next_at
    assert t.app.register_due() == 1
    with t.app.store.write() as db:
        db.execute(corruption)
    assert not t.app.work_one()
    with t.app.store.read() as db:
        assert db.execute("SELECT state FROM runs").fetchone()[0] == "cancelled"
        assert not db.execute("SELECT 1 FROM outbox").fetchone()
    assert not t.model.calls and not t.web.calls
