"""A native connection can be restored by an operator, never changed implicitly by a clock."""

from dataclasses import replace

import pytest

from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.scheduling import job_tasks, jobs

from .native_support import receive
from .support import ALICE, ROOM, deliver
from .test_job_console import PROFILE, delegated, panel, plan, post  # noqa: F401
from .test_job_tasks import CAPS, ONCE, change, current, request


@pytest.fixture
def bound(trial):
    trial.app.native_read = replace(trial.app.native_read, actions=True)
    trial.app.grant(ROOM, ALICE, CAPS)
    return trial


@pytest.mark.parametrize("switched", ["absent", "actions", "model"])
def test_automatic_handoff_pauses_until_the_same_connection_is_restored(
    bound, switched
):
    t = bound
    original = t.app.native_read
    change(t, **request(t))
    job = current(t)
    t.now[0] = job.next_at
    assert t.app.register_due() == 1
    t.app = t.reopen(
        {
            "absent": None,
            "actions": replace(original, actions=False),
            "model": replace(original, model="different"),
        }[switched]
    )
    rid = t.app.work_one()
    assert t.app.status(ROOM, ALICE, rid)["reason"] == "job_connection_changed"
    paused = current(t)
    assert paused.state == "paused" and paused.revision == job.revision + 1
    assert not t.model.calls and not t.web.calls
    assert "连接" in deliver(t).text
    assert not t.app.delivery.claim(ROOM, "desk")
    assert not t.app.work_one()
    t.now[0] = paused.next_at
    assert not t.app.register_due()
    listing = t.app.manage(ROOM, ALICE, "show", {"action": "list"})
    assert (
        "已暂停" in listing and "恢复原连接" in listing and original.key not in listing
    )
    args = {"action": "resume", "ref": paused.ref}
    with pytest.raises(Rejected, match="job_connection_changed"):
        t.app.preview(ROOM, ALICE, args)
    with pytest.raises(Rejected, match="job_connection_changed"):
        t.app.manage(ROOM, ALICE, "resume", args)
    t.app = t.reopen(original)
    assert current(t) == paused
    t.app.manage(ROOM, ALICE, "resume", args)
    assert current(t).state == "active" and current(t).next_at > t.now[0]
    with t.app.store.read() as db:
        assert job_tasks.stored(db, ROOM.key, job.id)["connection"] == original.key
    assert t.app.run_job(ROOM, ALICE, current(t).ref, "after")


def test_expired_binding_does_not_leave_a_ghost_one_off_or_affect_fixed_text(bound):
    t = bound
    change(t, **request(t, trigger=ONCE))
    due = current(t).next_at
    change(t, action="create", trigger=ONCE, text="开会")
    t.app.native_read = None
    t.now[0] = due
    assert t.app.register_due() == 2
    assert t.app.work_one()
    assert deliver(t).text == "定时提醒 · 开会"
    assert not t.app.jobs(ROOM, ALICE) and not t.model.calls and not t.web.calls
    assert "连接" in deliver(t).text
    assert not t.app.work_one() and not t.app.delivery.claim(ROOM, "desk")


def test_unbound_executor_never_uses_a_chat_model_or_suspends_a_matching_plan(bound):
    t = bound
    t.model.protocol = "other"  # registered connection, no matching native executor
    change(t, **request(t))
    t.now[0] = current(t).next_at
    assert t.app.register_due() == 1
    rid = t.app.work_one()
    assert t.app.status(ROOM, ALICE, rid)["reason"] == "service_unavailable"
    assert current(t).state == "active"
    assert not t.model.calls and not t.web.calls
    assert "没能完成" in deliver(t).text
    assert not t.app.delivery.claim(ROOM, "desk")


def test_console_cannot_adopt_a_different_connection(delegated):  # noqa: F811
    r = delegated
    r.app.native_read = replace(PROFILE, verification_id="another")
    changed = plan(r.mac)
    assert "重建委托" in changed["label"]
    assert PROFILE.key not in str(changed) and r.app.native_read.key not in str(changed)
    with pytest.raises(Rejected, match="job_connection_changed"):
        post(r.phone, {"action": "run_now", "ref": changed["ref"]}, key="manual")
    post(r.mac, {"action": "pause", "ref": changed["ref"]}, key="pause")
    paused = plan(r.mac)
    with pytest.raises(Rejected, match="job_connection_changed"):
        post(r.phone, {"action": "resume", "ref": paused["ref"]}, key="resume")
    post(r.mac, {"action": "cancel", "ref": paused["ref"]}, key="cancel")
    assert not r.app.jobs(ROOM, ALICE)


def test_chat_commit_checks_originating_turn_without_trusting_model_fields(bound):
    t = bound
    change(t, **request(t))
    change(t, action="pause", ref=current(t).ref)
    t.app.native_read = replace(t.app.native_read, model="other")
    rid = receive(t, "恢复之前的日程")
    args = {"action": "resume", "ref": current(t).ref}
    with (
        t.app.store.write() as db,
        pytest.raises(Rejected, match="job_connection_changed"),
    ):
        jobs.change(db, ROOM.key, ALICE, args, t.now[0], receipt_for=rid)
    assert current(t).state == "paused"
