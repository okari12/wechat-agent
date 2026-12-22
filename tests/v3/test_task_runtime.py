"""Runtime invariants using real queue handoff and controllable clocks."""

import pytest

from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.persistence.runtime import NATIVE_LEASE_MS, check_lease, claim_run

from .native_support import ARTICLE, FETCH, LINK, receive
from .support import ROOM, deliver, failed_delivery


class Crash(BaseException):
    pass


def crash(*args, **kwargs):
    raise Crash()


def test_unknown_external_call_is_recovered_before_deadline_and_never_replayed(trial):
    trial.web.pages = [crash, ARTICLE]
    trial.model.replies = [FETCH, "我没收到结果，不再重试。", "我没收到结果，不再重试。"]
    rid = receive(trial, "读一下 " + LINK)
    with pytest.raises(Crash):
        trial.app.work_one()
    trial.app.close()
    trial.app = trial.reopen()
    trial.now[0] += NATIVE_LEASE_MS - 1
    assert not trial.app.work_one()
    trial.now[0] += 1
    assert trial.app.work_one() == rid
    assert "result_unknown" in str(trial.model.calls[-1])
    assert deliver(trial).text == "我没收到结果，不再重试。" and len(trial.web.calls) == 1
    assert not trial.app.delivery.claim(ROOM, "desk")


def test_unknown_model_charge_is_not_reissued_after_worker_crash(trial):
    trial.model.replies = [crash, "多余调用"]
    rid = receive(trial)
    with pytest.raises(Crash):
        trial.app.work_one()
    trial.now[0] += NATIVE_LEASE_MS
    assert trial.app.work_one() == rid and len(trial.model.calls) == 1
    failed_delivery(trial, "result_unknown")


def test_expired_owner_cannot_renew_or_submit_under_new_lease(trial):
    receive(trial)
    with trial.app.store.write() as db:
        old = claim_run(db, trial.now[0])
        trial.now[0] += NATIVE_LEASE_MS
        new = claim_run(db, trial.now[0])
        assert old["id"] == new["id"] and old["lease"] != new["lease"]
        assert old["read"]["started"] == new["read"]["started"]
        with pytest.raises(Rejected, match="lease_lost"):
            check_lease(db, old, trial.now[0])


def test_crash_after_model_billing_before_batch_save_cannot_replay_model_or_tool(trial, monkeypatch):
    from wechat_agent.v3.execution import steps

    r = trial
    r.model.replies = [FETCH, "不该再次计费"]
    rid = receive(r, "读一下 " + LINK)
    with monkeypatch.context() as patch:
        patch.setattr(steps, "accept", crash)
        with pytest.raises(Crash):
            r.app.work_one()
    r.now[0] += NATIVE_LEASE_MS
    assert r.app.work_one() == rid and len(r.model.calls) == 1
    failed_delivery(r, "result_unknown")
    assert not r.web.calls
