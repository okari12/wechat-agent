"""Manual dispatch must obtain the same share slot as background workers."""

import pytest

from wechat_agent.v3.app import Message, Scope
from wechat_agent.v3.runtime import claim_inline_share, claim_run, finish_run

from .native_support import ARTICLE, FETCH, LINK
from .support import ALICE, ROOM, bind
from .test_shares import ALLOW, OK, READ, URL
from .test_shares import web as web  # noqa: PLC0414 - shared pytest fixture


def hold_share(app, now):
    with app.store.write() as db:
        return claim_run(db, now, lane="share")


@pytest.mark.parametrize("native", [True, False])
def test_manual_transfer_waits_without_rerunning_selection(request, native):
    r = request.getfixturevalue("trial" if native else "web")
    r.app.grant(ROOM, "eve", {"links.read", "web.search"})
    if native:
        r.web.pages = [ARTICLE]
        r.model.replies = [FETCH, FETCH, "周五"]
        reader = r.web
    else:
        bind(r.app, ROOM, ALICE, "first", READ)
        bind(r.app, ROOM, "eve", "other", READ)
        r.model.replies = [ALLOW, OK]
        reader = r.reader
    question = "帮忙读一下 " + (LINK if native else URL)
    first = r.app.receive(ROOM, Message("first", ALICE, question, r.now[0], True))
    assert r.app.work_one(lane="chat") == first
    active = hold_share(r.app, r.now[0])
    assert active["id"] == first
    second = r.app.receive(ROOM, Message("other", "eve", question, r.now[0], True))
    assert r.app.work_one() == second
    assert not reader.calls
    assert r.app.status(ROOM, "eve", second)["state"] == "queued"
    assert len(r.model.calls) == (2 if native else 0)
    assert r.app.work_one() is None
    with r.app.store.write() as db:
        assert db.execute("SELECT tick FROM dispatch_turn WHERE lane='share'").fetchone()[0] == 1
        finish_run(db, active, "cancelled", "user_cancelled", r.now[0])
    assert r.app.work_one() == second
    assert len(reader.calls) == 1
    assert r.app.status(ROOM, "eve", second)["attempts"] == 1
    assert len(r.model.calls) == (3 if native else 2)


def test_inline_transfer_owns_share_until_commit_and_releases_chat(trial):
    r = trial
    rid = r.app.receive(ROOM, Message("first", ALICE, "读一下 " + LINK, r.now[0], True))
    observed = []

    def read(*args, **kwargs):
        with r.app.store.read() as db:
            observed.extend(
                row[0]
                for row in db.execute(
                    "SELECT lane FROM dispatch_turn d JOIN runs r ON d.s=r.s AND d.run=r.id "
                    "AND d.lease=r.lease WHERE r.state='running' AND r.id=?",
                    (rid,),
                )
            )
        return ARTICLE

    r.web.read = read
    r.model.replies = [FETCH, "周五"]
    assert r.app.work_one() == rid
    assert observed == ["share"]
    assert r.app.status(ROOM, ALICE, rid)["state"] == "committed"


def test_manual_handoff_rollback_preserves_chat_and_fairness_clock(trial):
    now = trial.now[0]
    rid = trial.app.receive(ROOM, Message("inline", ALICE, "读一下 " + LINK, now, True))
    with trial.app.store.write() as db:
        run = claim_run(db, now)
    with pytest.raises(RuntimeError, match="rollback"), trial.app.store.write() as db:
        assert claim_inline_share(db, run, now)
        raise RuntimeError("rollback")
    with trial.app.store.write() as db:
        assert list(map(tuple, db.execute("SELECT lane,run,lease,tick FROM dispatch_turn"))) == [
            ("chat", rid, run["lease"], 1)
        ]
        assert claim_inline_share(db, run, now)
        assert claim_inline_share(db, run, now)
        assert db.execute("SELECT tick FROM dispatch_turn WHERE lane='share'").fetchone()[0] == 1


def test_manual_transfer_yields_to_next_group_in_share_rotation(trial):
    r = trial
    now = r.now[0]
    other = Scope("account", "group", "another")
    r.app.configure(other, enabled=True)
    r.model.replies = [FETCH, "周五", FETCH, "周五"]
    r.web.pages = [ARTICLE, ARTICLE]

    def request(key):
        return r.app.receive(ROOM, Message(key, ALICE, "读一下 " + LINK, now, True))

    first = request("first")
    assert r.app.work_one() == first
    second = request("second")
    queued = r.app.receive(other, Message("waiting", ALICE, "读一下 " + LINK, now, True))
    with r.app.store.write() as db:
        db.execute("UPDATE read_runs SET lane='share' WHERE run=?", (queued,))
    assert r.app.work_one(lane=None) == second
    assert len(r.web.calls) == 1
    with r.app.store.write() as db:
        winner = claim_run(db, now, lane="share")
        assert winner["id"] == queued
        finish_run(db, winner, "cancelled", "user_cancelled", now)
    assert r.app.work_one() == second
    assert len(r.web.calls) == 2 and len(r.model.calls) == 4
