"""Human scheduling intents use a trusted anchor and the same policy as the console."""
import pytest

from wechat_agent.v3.contracts import Message, Rejected
from wechat_agent.v3.scheduling.calendar import DAY, display

from .support import ALICE, MONTH, ROOM, bind, deliver, failed_delivery

MINUTE = 60_000
ONCE = dict(MONTH, trigger={"kind": "at", "after_minutes": 30})
INTERVAL = dict(MONTH, trigger={"kind": "every", "minutes": 120})


def test_relative_time_bound_to_reception_for_ordinary_member_across_restarts(rig):
    start = rig.now[0]
    request = Message("r", "bob", "半小时后提醒我发月报", start - 12_000, True)
    run = rig.app.receive(ROOM, request)
    rig.now[0] += 82_000
    bind(rig.app, ROOM, "bob", "r", ONCE)
    assert rig.app.work_one() == run
    due = start + 30 * MINUTE
    job, = rig.app.jobs(ROOM, "bob")
    assert job.next_at == due and job.rule == {"kind": "at", "at_ms": due}
    assert display(due) in deliver(rig).text
    rig.app = rig.reopen()
    assert rig.app.receive(ROOM, request) == run
    rig.now[0] = due - 1
    assert not rig.app.register_due()
    rig.now[0] += 1
    assert rig.app.register_due() == 1
    rig.app = rig.reopen()
    assert not rig.app.register_due()
    assert "发月报" in deliver(rig).text
    assert not rig.app.jobs(ROOM, "bob") and not rig.app.delivery.claim(ROOM, "desk")
    assert not rig.model.calls


def test_at_absolute_edit_revalidates_and_cancel_can_stop_pending_once(rig):
    rig.app.grant(ROOM, "bob", set())
    absolute = {"kind": "at", "local": "2028-02-29 17:01"}
    args = dict(ONCE, trigger=absolute)
    assert rig.app.preview(ROOM, "bob", args)["cron"] is None
    rig.app.manage(ROOM, "bob", "first", ONCE)
    old, = rig.app.jobs(ROOM, "bob")
    change = {"action": "edit", "ref": old.ref, "changes": {"local": absolute["local"]}}
    rig.app.manage(ROOM, "bob", "move", change)
    job, = rig.app.jobs(ROOM, "bob")
    assert display(job.next_at) == absolute["local"] and job.id == old.id
    with pytest.raises(Rejected):
        rig.app.manage(ROOM, "bob", "skip", {"action": "skip", "ref": job.ref})
    rig.now[0] = job.next_at
    assert rig.app.register_due() == 1
    pending, = rig.app.jobs(ROOM, "bob")
    assert "等待" in rig.app.manage(ROOM, "bob", "list", {"action": "list"})
    rig.app.manage(ROOM, "bob", "cancel", {"action": "cancel", "ref": pending.ref})
    assert not rig.app.delivery.claim(ROOM, "desk") and not rig.app.jobs(ROOM, "bob")


def test_once_overdue_paused_expired_and_cannot_become_a_recurring_plan(rig):
    app = rig.app
    app.grant(ROOM, "bob", set())
    app.manage(ROOM, "bob", "a", ONCE)
    job, = app.jobs(ROOM, "bob")
    for patch in ({"kind": "daily"}, {"at_ms": rig.now[0]}, {"day": 5}):
        with pytest.raises(Rejected):
            app.manage(ROOM, "bob", "edit", {"action": "edit", "ref": job.ref, "changes": patch})
    app.manage(ROOM, "bob", "p", {"action": "pause", "ref": job.ref})
    rig.now[0] = job.next_at + DAY
    paused, = app.jobs(ROOM, "bob")
    with pytest.raises(Rejected, match="time_passed"):
        app.manage(ROOM, "bob", "r", {"action": "resume", "ref": paused.ref})
    app.manage(ROOM, "bob", "new", ONCE)
    app.grant(ROOM, "bob", {"history.read"})
    rig.now[0] += DAY
    assert app.register_due() == 1 and not app.delivery.claim(ROOM, "desk")
    assert app.jobs(ROOM, "bob") == [paused]


def test_fixed_interval_never_shifts_phase_or_backfills_a_burst(rig):
    app, start = rig.app, rig.now[0]
    app.grant(ROOM, "bob", set(), denied={"schedule.repeat"})
    with pytest.raises(Rejected, match="repeat_forbidden"):
        app.manage(ROOM, "bob", "forged", INTERVAL)
    bind(app, ROOM, ALICE, "i", INTERVAL)
    app.receive(ROOM, Message("i", ALICE, "每两小时提醒我发月报", start, True))
    rig.now[0] += 12_500
    app.work_one()
    assert "每120分钟" in deliver(rig).text
    job, = app.jobs(ROOM, ALICE)
    step = 120 * MINUTE
    assert job.next_at == start + step
    with pytest.raises(Rejected, match="duplicate_job"):
        app.manage(ROOM, ALICE, "dupe", INTERVAL)
    app.manage(ROOM, ALICE, "skip", {"action": "skip", "ref": job.ref})
    rig.now[0] = start + step
    assert not app.register_due()
    rig.now[0] = start + 1502 * step + 7 * MINUTE
    assert rig.reopen().register_due() == 1
    assert deliver(rig).text.endswith("发月报") and not app.register_due()
    assert app.jobs(ROOM, ALICE)[0].next_at == start + 1503 * step
    assert not rig.model.calls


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


def test_expired_relative_during_planning_has_an_explicit_result(rig):
    job = dict(ONCE, trigger={"kind": "at", "after_minutes": 1})
    bind(rig.app, ROOM, ALICE, "at", job)
    run = rig.app.receive(ROOM, Message("at", ALICE, "一分钟后提醒发月报", rig.now[0], True))
    rig.now[0] += MINUTE + 1
    assert rig.app.work_one() == run
    failed_delivery(rig, "time_passed")
    assert not rig.app.jobs(ROOM, ALICE)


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


def test_cannot_force_foreign_paused_revoked_or_expired_runs(rig):
    app = rig.app
    app.manage(ROOM, ALICE, "a", MONTH)
    job, = app.jobs(ROOM, ALICE)
    with pytest.raises(Rejected, match="stale_job"):
        app.run_job(ROOM, "bob", job.ref, "x")
    run = app.run_job(ROOM, ALICE, job.ref, "x")
    app.grant(ROOM, ALICE, set(), denied={"schedule.repeat"})
    assert not app.delivery.claim(ROOM, "desk")
    with pytest.raises(Rejected, match="access_changed"):
        app.run_job(ROOM, ALICE, job.ref, "x")
    paused, = app.jobs(ROOM, ALICE)
    assert paused.state == "paused" and app.status(ROOM, ALICE, run)["state"] == "committed"
    with pytest.raises(Rejected, match="stale_job"):
        app.run_job(ROOM, ALICE, paused.ref, "y")


def test_interval_policy_change_prevents_old_send_and_resumption_at_excessive_rate(rig):
    app = rig.app
    app.manage(ROOM, ALICE, "i", INTERVAL)
    job, = app.jobs(ROOM, ALICE)
    rig.now[0] = job.next_at
    assert app.register_due() == 1
    app.set_schedule_policy(ROOM, per_member=3, per_scope=10, min_interval=180)
    assert not app.delivery.claim(ROOM, "desk")
    job, = app.jobs(ROOM, ALICE)
    assert job.state == "paused"
    with pytest.raises(Rejected, match="interval_too_short"):
        app.manage(ROOM, ALICE, "r", {"action": "resume", "ref": job.ref})
    app.manage(ROOM, ALICE, "e", {"action": "edit", "ref": job.ref, "changes": {"minutes": 200}})
    edited, = app.jobs(ROOM, ALICE)
    app.manage(ROOM, ALICE, "r", {"action": "resume", "ref": edited.ref})
    assert app.jobs(ROOM, ALICE)[0].next_at == rig.now[0] + 200 * MINUTE
