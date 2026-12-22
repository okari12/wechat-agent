"""Human scheduling intents use a trusted anchor and the same policy as the console."""
import pytest

from wechat_agent.v3.contracts import Rejected

from .support import ALICE, MONTH, ROOM, deliver

MINUTE = 60_000
ONCE = dict(MONTH, trigger={"kind": "at", "after_minutes": 30})
INTERVAL = dict(MONTH, trigger={"kind": "every", "minutes": 120})


@pytest.mark.parametrize("trigger", [
    {"kind": "at", "after_minutes": True}, {"kind": "at", "after_minutes": 0},
    {"kind": "at", "local": "2027-02-29 10:00"}, {"kind": "at", "local": "2001-01-01 10:00"},
    {"kind": "at", "at_ms": 2_000_000_000_000}, {"kind": "at", "after_minutes": 5, "target": "other"},
    {"kind": "every", "minutes": 1}, {"kind": "every", "minutes": "15"},
    {"kind": "every", "minutes": 90, "anchor": 0}, {"kind": "cron", "expression": "* * * * *"},
    {"kind": "cron", "expression": "5 10 7 * 2"}, {"kind": "cron", "expression": "0 9 4 * * | command"},
])
def test_invalid_time_or_untrusted_internal_fields_rejected(rig, trigger):
    with pytest.raises(Rejected):
        rig.app.manage(ROOM, ALICE, "a", dict(ONCE, trigger=trigger))
    assert not rig.app.jobs(ROOM, ALICE)


def test_canonical_cron_and_quotas_share_one_service(rig):
    app = rig.app
    app.set_schedule_policy(ROOM, per_member=1, per_scope=2, min_interval=60)
    cron = dict(MONTH, trigger={"kind": "cron", "expression": "0 9 4 * *"})
    assert app.preview(ROOM, ALICE, cron) == app.preview(ROOM, ALICE, MONTH)
    assert app.preview(ROOM, ALICE, dict(cron, trigger={"kind": "cron", "expression": "0 10 * * 0"}))["rule"]["weekday"] == 7
    with pytest.raises(Rejected, match="interval_too_short"):
        app.preview(ROOM, ALICE, dict(ONCE, trigger={"kind": "every", "minutes": 30}))
    app.manage(ROOM, ALICE, "a", MONTH)
    app.grant(ROOM, "bob", set())
    app.grant(ROOM, "other", set())
    app.manage(ROOM, "bob", "a", ONCE)
    for actor in (ALICE, "other"):
        with pytest.raises(Rejected, match="schedule_limit"):
            rig.reopen().manage(ROOM, actor, "b", ONCE)
    with pytest.raises(Rejected):
        app.set_schedule_policy(ROOM, per_member=True, per_scope=1, min_interval=60)
    assert app.schedule_policy(ROOM)["used"] == 2


def test_manual_is_independent_idempotent_and_suppresses_overlapping_tick(rig):
    app = rig.app
    app.manage(ROOM, ALICE, "plan", INTERVAL)
    job, = app.jobs(ROOM, ALICE)
    rig.now[0] = job.next_at - 2000
    run = app.run_job(ROOM, ALICE, job.ref, "manual")
    assert rig.reopen().run_job(ROOM, ALICE, job.ref, "manual") == run
    assert app.jobs(ROOM, ALICE) == [job]
    with pytest.raises(Rejected, match="job_busy"):
        app.run_job(ROOM, ALICE, job.ref, "other")
    rig.now[0] = job.next_at
    assert app.register_due() == 1
    assert app.run_job(ROOM, ALICE, job.ref, "manual") == run
    assert app.status(ROOM, ALICE, run)["state"] == "committed"
    assert deliver(rig).text.endswith("发月报") and not app.delivery.claim(ROOM, "desk")
    with app.store.read() as db:
        tick = db.execute("SELECT state,reason FROM runs WHERE job=? AND occurrence=?", (job.id, job.next_at)).fetchone()
        assert tuple(tick) == ("silent", "overlap")
    other, = app.jobs(ROOM, ALICE)
    assert other.next_at == job.next_at + 120 * MINUTE
    with pytest.raises(Rejected, match="command_conflict"):
        app.run_job(ROOM, ALICE, other.ref, "manual")
    rig.now[0] = other.next_at
    with pytest.raises(Rejected, match="job_due"):
        app.run_job(ROOM, ALICE, other.ref, "b")
    assert app.register_due() == 1
    assert "发月报" in deliver(rig).text
