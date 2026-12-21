"""The host binds an execution to current, same-author inputs across restarts."""

import json

import pytest

from wechat_agent.v3.context import request_view
from wechat_agent.v3.contracts import Message
from wechat_agent.v3.intake.burst import QUIET_MS

from .native_support import FETCH, LINK, receive
from .support import ALICE, ROOM, deliver


def inspect(r, rid):
    with r.app.store.read() as db:
        run = db.execute("SELECT * FROM runs WHERE s=? AND id=?", (ROOM.key, rid)).fetchone()
        return request_view.capture(db, run)


def test_sources_retain_event_local_spans_but_only_a_fingerprint_is_checkpointed(trial):
    r = trial
    r.app.merge_ms = QUIET_MS
    first, second = "这是第一句", "这是第二句"
    rid = receive(r, first, key="event1")
    r.now[0] += 50
    assert r.app.receive(ROOM, Message("event2", ALICE, second, r.now[0])) == rid
    events, source = inspect(r, rid)
    assert events[0]["body"] == first + "\n" + second
    assert [(s.purpose, s.event, s.start, s.end) for s in source.spans] == [
        ("direct", "event1", 0, len(first)),
        ("fragment", "event2", 0, len(second)),
    ]
    assert source.tracking().dump() == {"binding": source.fingerprint}
    assert all(x not in source.fingerprint for x in (first, second, ALICE, "event1"))
    with r.app.store.write() as db:
        db.execute("INSERT INTO goal_results VALUES(?,?,1,1,'answer','completed','ok','[]')", (ROOM.key, rid))
    r.app.exclude(ROOM, "event2")
    with r.app.store.read() as db:
        assert db.execute("SELECT count(*) FROM goal_results WHERE run=?", (rid,)).fetchone()[0] == 0


def test_mention_of_an_earlier_question_cannot_turn_the_material_into_a_fresh_direct_command(trial):
    r = trial
    earlier = "明天帮我安排一下？"
    assert r.app.receive(ROOM, Message("prior", ALICE, earlier, r.now[0])) is None
    r.now[0] += 100
    rid = receive(r, "", key="mention")
    events, source = inspect(r, rid)
    assert source.bound and not source.continuing and events[-1]["body"] == earlier
    assert [(s.purpose, s.event, s.end) for s in source.spans] == [
        ("bound_text", "prior", len(earlier)),
        ("mention", "mention", 0),
    ]


def test_quoted_text_is_not_part_of_the_new_instruction(trial):
    r = trial
    r.app.receive(ROOM, Message("source", "other", "每月4号提醒我发月报", r.now[0]))
    rid = receive(r, "他说的是什么意思", reply_to="source")
    events, source = inspect(r, rid)
    assert source.spans[0] == request_view.Span("source", 1, "reference", 0, 0)
    assert all("月报" not in e["body"] for e in events)


@pytest.mark.parametrize(
    "change,reason",
    [
        ("legacy", "service_unavailable"),
        ("different_event", "missing_authorization"),
        ("different_source", "missing_authorization"),
    ],
)
def test_recovery_does_not_use_an_old_authorization_to_read_new_material(trial, change, reason):
    r = trial
    r.model.replies = [FETCH]
    rid = receive(r, "读 " + LINK)
    assert r.app.work_one(lane="chat") == rid
    with r.app.store.write() as db:
        saved = json.loads(db.execute("SELECT checkpoint FROM read_runs WHERE run=?", (rid,)).fetchone()[0])
        if change == "legacy":
            saved["extensions"].pop("request_v1")
        elif change == "different_event":
            db.execute(
                "UPDATE events SET body='不再读取原文' WHERE s=? AND key=(SELECT event FROM runs WHERE id=?)",
                (ROOM.key, rid),
            )
        else:
            saved["extensions"]["request_v1"]["binding"] = "wrong"
        db.execute("UPDATE read_runs SET checkpoint=? WHERE run=?", (json.dumps(saved), rid))
    profile = r.app.native_read
    r.app.close()
    r.app = r.reopen(profile)
    assert r.app.work_one(lane="share") == rid
    assert r.app.status(ROOM, ALICE, rid)["reason"] == reason
    assert not r.web.calls and len(r.model.calls) == 1
    assert LINK not in deliver(r).text and not r.app.jobs(ROOM, ALICE)
