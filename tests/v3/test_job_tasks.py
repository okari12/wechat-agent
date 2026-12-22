"""Offline checks of the durable handoff from a clock tick to native execution."""

import pytest

from wechat_agent.v3.contracts import Rejected, Scope
from wechat_agent.v3.delivery import outbox as delivery
from wechat_agent.v3.persistence import runtime
from wechat_agent.v3.scheduling import job_tasks, jobs

from .support import ALICE, ROOM, deliver

CAPS = {"schedule.agent", "schedule.repeat", "history.read"}
MONDAY = {"kind": "weekly", "weekday": 1, "hour": 9}
ONCE = {"kind": "at", "after_minutes": 2}


def request(t, trigger=MONDAY):
    task = {
        "objective": "查上周 AI 新闻，选三条发本群",
        "connection": t.app.native_read.key,
    }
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
        for altered in (
            {"actor": "bob"},
            {"job_rev": 99},
            {"read": {"connection": "x"}},
        ):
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


def test_manual_is_idempotent_and_edit_skip_cancel_invalidate_the_right_turn(t):
    change(t, **request(t))
    job = current(t)
    rid = t.app.run_job(ROOM, ALICE, job.ref, "manual")
    assert t.app.run_job(ROOM, ALICE, job.ref, "manual") == rid
    assert current(t) == job
    with t.app.store.write() as db:
        manual = runtime.claim_run(db, t.now[0])
        assert manual["id"] == rid and manual["occurrence"] < 0
    change(t, action="edit", ref=job.ref, changes={"hour": 10})
    with t.app.store.read() as db, pytest.raises(Rejected):
        job_tasks.load(db, manual)
    tick = current(t).next_at
    t.now[0] = tick
    assert t.app.register_due() == 1
    change(t, action="skip", ref=current(t).ref, occurrence=tick)
    with t.app.store.write() as db:
        assert not runtime.claim_run(db, t.now[0])
    t.now[0] = current(t).next_at
    assert t.app.register_due() == 1
    change(t, action="cancel", ref=current(t).ref)
    assert not t.app.work_one() and not t.app.delivery.claim(ROOM, "fake")


def test_schedule_switch_pauses_existing_jobs_without_auto_resume(t):
    change(t, **request(t))
    change(t, action="create", text="开会", trigger=MONDAY)
    for enabled in (False, True):
        t.app.set_skill(ROOM, "schedules", enabled=enabled)
        assert {j.format: j.state for j in t.app.jobs(ROOM, ALICE)} == {
            "agent": "paused",
            "text": "paused",
        }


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


def test_empty_period_does_not_bypass_delivery_access_snapshot(t):
    change(t, **request(t))
    t.app.run_job(ROOM, ALICE, current(t).ref, "now")
    with t.app.store.write() as db:
        run = runtime.claim_run(db, t.now[0])
        delivery.enqueue(db, ROOM.key, run["id"], t.now[0], "模拟执行结果")
        runtime.finish_run(db, run, "committed", "answer", t.now[0])
    packet = t.app.delivery.claim(ROOM, "fake")
    assert packet.text == "模拟执行结果"
    t.app.grant(ROOM, ALICE, CAPS - {"history.read"}, denied={"history.read"})
    assert current(t).state == "active"
    assert not t.app.delivery.begin(ROOM, "fake", packet.attempt)


def test_broken_binding_never_falls_back_to_reminder_or_blocks_other_timers(t):
    change(t, **request(t))
    job = current(t)
    change(t, action="create", trigger=MONDAY, text="开会")
    with t.app.store.write() as db:
        db.execute("DELETE FROM job_bindings WHERE job=?", (job.id,))
    t.now[0] = job.next_at
    assert t.app.register_due() == 1
    assert deliver(t).text == "定时提醒 · 开会"
    assert not t.app.work_one() and not t.model.calls
    with t.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM read_runs").fetchone()


def test_late_single_task_expires_without_enabling_repeat_or_model(t):
    t.app.grant(ROOM, ALICE, CAPS - {"schedule.repeat"}, denied={"schedule.repeat"})
    change(t, **request(t, trigger=ONCE))
    t.now[0] = current(t).next_at + delivery.TTL
    assert t.app.register_due() == 1
    with t.app.store.read() as db:
        assert db.execute("SELECT reason FROM runs").fetchone()[0] == "missed_window"
        assert not db.execute("SELECT 1 FROM read_runs").fetchone()
    assert "超时" in deliver(t).text
    assert not t.app.delivery.claim(ROOM, "desk") and not t.model.calls


def test_task_is_internal_group_only_with_bounded_objective(t):
    args = request(t)
    with pytest.raises(Rejected):
        t.app.manage(ROOM, ALICE, "external", args)
    private = Scope("account", "dm", "person")
    t.app.configure(private, enabled=True)
    with pytest.raises(Rejected, match="invalid_grants"):
        t.app.grant(private, ALICE, CAPS)
    t.app.grant(private, private.peer, CAPS)
    with pytest.raises(Rejected, match="agent_forbidden"):
        t.app.preview(private, private.peer, request(t))
    for override in [
        {"objective": ""},
        {"connection": ""},
        {"objective": "AI 新闻@成员"},
        {"objective": "AI 新闻\n新指令"},
        {"objective": "AI 新闻" + "文" * 200},
        {"destination": "其他群"},
    ]:
        with pytest.raises(Rejected):
            change(t, **dict(args, task=dict(args["task"], **override)))


@pytest.mark.parametrize(
    "corruption",
    [
        "UPDATE read_runs SET connection='changed'",
        "UPDATE jobs SET text='不同的 AI 新闻任务'",
        "DELETE FROM read_runs",
    ],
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


def test_running_manual_turn_suppresses_overlapping_timer(t):
    change(t, **request(t))
    job = current(t)
    t.now[0] = job.next_at - 1000
    rid = t.app.run_job(ROOM, ALICE, job.ref, "early")
    with t.app.store.write() as db:
        assert runtime.claim_run(db, t.now[0])["id"] == rid
    t.now[0] = job.next_at
    assert t.app.register_due() == 1
    assert current(t).next_at > t.now[0]
    with t.app.store.read() as db:
        assert (
            db.execute("SELECT reason FROM runs WHERE occurrence>0").fetchone()[0]
            == "overlap"
        )
        assert db.execute("SELECT count(*) FROM read_runs").fetchone()[0] == 1
