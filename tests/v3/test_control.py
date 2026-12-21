"""The control plane and the chat skill must check the same schedule versions."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from evals.v3.scenarios import FRIDAY, MONTHLY
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.scheduling.calendar import DAY, display, stamp

from .support import ALICE, MONTH, ROOM, WEEK, ask, deliver


def test_preview_and_command_idempotency_do_not_advance_clock(rig):
    sample = rig.app.preview(ROOM, ALICE, WEEK)
    assert sample["cron"] == "0 21 * * 5" and sample["zone"] == "Asia/Shanghai"
    assert sample["next_at"] == stamp(FRIDAY)
    assert not rig.app.jobs(ROOM, ALICE)
    answer = rig.app.manage(ROOM, ALICE, "a", WEEK)
    assert "已设置" in answer
    first, = rig.app.jobs(ROOM, ALICE)
    assert rig.app.manage(ROOM, ALICE, "a", WEEK) == answer
    with pytest.raises(Rejected, match="conflict"):
        rig.app.manage(ROOM, ALICE, "a", MONTH)
    assert rig.app.jobs(ROOM, ALICE) == [first]
    assert rig.app.delivery.claim(ROOM, "desk") is None
    assert not rig.model.calls


def test_chat_wins_version_race_with_phone(rig):
    ask(rig, "m", MONTHLY, MONTH)
    deliver(rig)
    job, = rig.app.jobs(ROOM, ALICE)
    command = {"action": "edit", "ref": job.ref, "changes": {"day": 6}}
    preview = rig.app.preview(ROOM, ALICE, command)
    assert display(preview["next_at"]) == "2027-01-06 09:00"
    ask(rig, "e", "改五号", {**command, "changes": {"day": 5}})
    assert "2027-01-05 09:00" in deliver(rig).text
    with pytest.raises(Rejected, match="stale_job"):
        rig.app.manage(ROOM, ALICE, "phone", command)
    latest, = rig.app.jobs(ROOM, ALICE)
    assert latest.id == job.id and latest.revision == 2 and latest.rule["day"] == 5


def test_concurrent_commands_have_one_winner_and_one_stale_version(rig):
    rig.app.manage(ROOM, ALICE, "a", MONTH)
    job, = rig.app.jobs(ROOM, ALICE)
    other = rig.reopen()
    barrier = Barrier(2)

    def update(pair):
        service, day = pair
        barrier.wait(3)
        try:
            service.manage(ROOM, ALICE, str(day), {"action": "edit", "ref": job.ref, "changes": {"day": day}})
        except Rejected as error:
            return str(error)
        return "done"

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(update, [(rig.app, 5), (other, 6)])) == ["done", "stale_job"]
    assert rig.app.jobs(ROOM, ALICE)[0].revision == 2


def test_skip_is_durable_and_recalculation_cannot_restore_skipped_instant(rig):
    rig.app.manage(ROOM, ALICE, "a", MONTH)
    job, = rig.app.jobs(ROOM, ALICE)
    rig.app.manage(ROOM, ALICE, "b", {"action": "skip", "ref": job.ref})
    app = rig.reopen()
    current, = app.jobs(ROOM, ALICE)
    app.manage(ROOM, ALICE, "c", {"action": "edit", "ref": current.ref, "changes": {"hour": 9}})
    assert display(app.jobs(ROOM, ALICE)[0].next_at) == "2027-02-04 09:00"
    with app.store.read() as db:
        assert db.execute("SELECT occurrence FROM exceptions WHERE s=? AND job=?",
                          (ROOM.key, job.id)).fetchone()[0] == job.next_at
    rig.now[0] = job.next_at
    assert app.register_due() == 0


def test_changed_expiration_and_disabled_owner_cannot_send(rig):
    rig.app.manage(ROOM, ALICE, "a", MONTH)
    job, = rig.app.jobs(ROOM, ALICE)
    rig.now[0] = job.next_at
    assert rig.app.register_due() == 1
    packet = rig.app.delivery.claim(ROOM, "desk")
    # An earlier preview for the January occurrence must not skip February.
    with pytest.raises(Rejected, match="stale_job"):
        rig.app.manage(ROOM, ALICE, "b", {"action": "skip", "ref": job.ref})
    current, = rig.app.jobs(ROOM, ALICE)
    rig.app.manage(ROOM, ALICE, "c", {"action": "cancel", "ref": current.ref})
    assert not rig.app.delivery.begin(ROOM, "desk", packet.attempt)
    assert rig.app.delivery.claim(ROOM, "desk") is None
    rig.app.grant(ROOM, ALICE, set())
    with pytest.raises(Rejected):
        rig.app.manage(ROOM, ALICE, "a", MONTH)
    assert not rig.app.jobs(ROOM, ALICE)


def test_expired_daily_report_does_not_arrive_after_midnight(rig):
    first = {"action": "create", "trigger": {"kind": "daily", "hour": 23}, "period": "today"}
    rig.app.manage(ROOM, ALICE, "a", first)
    job, = rig.app.jobs(ROOM, ALICE)
    rig.now[0] = job.next_at + DAY // 12
    assert rig.app.register_due() == 1
    assert rig.app.work_one() is None
    assert rig.app.delivery.claim(ROOM, "desk") is None
    with rig.app.store.read() as db:
        row = db.execute("SELECT state,reason FROM runs WHERE job=?", (job.id,)).fetchone()
        assert tuple(row) == ("expired", "missed_window")
