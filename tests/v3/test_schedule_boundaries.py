"""A command can only act on a visible list. A receipt can only resolve its own occurrence."""

from dataclasses import replace

import pytest

from .native_support import run, tools
from .support import ALICE, MONTH, ROOM, deliver


@pytest.fixture
def ready(trial):
    r = trial
    r.app.native_read = replace(r.app.native_read, actions=True)
    r.app.grant(ROOM, ALICE, {"history.read", "schedule.repeat"})
    r.app.manage(ROOM, ALICE, "month", MONTH)
    return r


def propose(**values):
    return tools(("write", "schedule", values))


def change(r, text, action, *, target="发月报", key="control", stop="已设置", **fields):
    r.model.replies = [propose(action=action, target=target, **fields), stop]
    return run(r, text, key=key)


def exceptions(r):
    with r.app.store.read() as db:
        return [
            row[0]
            for row in db.execute(
                "SELECT occurrence FROM exceptions WHERE s=? ORDER BY occurrence", (ROOM.key,)
            )
        ]


@pytest.mark.parametrize("state", ["begun", "uncertain", "confirmed", "begun_between"])
def test_a_skip_never_undoes_a_send_permit_or_changes_its_receipt(ready, state):
    ready.now[0] = ready.app.jobs(ROOM, ALICE)[0].next_at
    assert ready.app.register_due() == 1
    (job,) = ready.app.jobs(ROOM, ALICE)
    pending = ready.app.delivery.claim(ROOM, "desk")

    def begin():
        assert ready.app.delivery.begin(ROOM, "desk", pending.attempt)
        return "已跳过这次"

    if state != "begun_between":
        begin()
    if state in ("uncertain", "confirmed"):
        ready.app.delivery.receipt(ROOM, "desk", pending.attempt, state)
    rid = change(ready, "跳过本次发月报", "skip", occurrence="pending", stop=begin if state == "begun_between" else "这条可能已经在发了。")
    assert ready.app.status(ROOM, ALICE, rid)["reason"] == "stale_job"
    assert ready.app.jobs(ROOM, ALICE) == [job] and not exceptions(ready)
    if state in ("begun", "begun_between"):
        assert ready.app.delivery.receipt(ROOM, "desk", pending.attempt, "confirmed") == "confirmed"
    assert "已跳过" not in deliver(ready).text
