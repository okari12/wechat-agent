"""Do not lose the sentence after a bare mention. Persist quiet-time and attribution."""
import json

import pytest

from wechat_agent.v3.contracts import Message, Rejected, Scope
from wechat_agent.v3.intake.burst import HARD_MS, QUIET_MS
from wechat_agent.v3.persistence.runtime import inputs

from .support import ALICE, ROOM, bind, deliver


@pytest.fixture
def joined(rig):
    rig.app.merge_ms = QUIET_MS
    return rig


def say(rig, key, text, *, direct=False, actor=ALICE, ms=0, reply="", scope=ROOM):
    rig.now[0] += ms
    return rig.app.receive(scope, Message(key, actor, text, rig.now[0], direct, reply_to=reply))


def test_empty_mention_waits_only_for_the_same_person_in_the_same_room_and_only_once(joined):
    rig = joined
    other = Scope("account", "group", "other")
    rig.app.configure(other, enabled=True)
    assert say(rig, "mention", "", direct=True) is None
    assert not say(rig, "bob", "我有事", actor="bob")
    assert not say(rig, "other", "隔壁", scope=other)
    assert not rig.app.work_one()
    rig.app = rig.reopen()
    rig.app.merge_ms = QUIET_MS
    run = say(rig, "q", "需要一点帮助", ms=3000)
    assert run
    assert QUIET_MS == 600 and HARD_MS == 3000
    rig.now[0] += QUIET_MS - 1
    assert not rig.app.work_one()
    rig.now[0] += 1
    rig.model.replies = ["可以帮你记住偏好。"]
    assert rig.app.work_one() == run and "记住" in deliver(rig).text
    assert not say(rig, "new", "其他消息", ms=90_001)
    assert "隔壁" not in str(rig.model.calls) and "我有事" not in str(rig.model.calls)


def test_bare_mention_stops_at_timeout_other_mention_and_backfill(joined):
    rig = joined
    say(rig, "a", "", direct=True)
    assert say(rig, "b", "没问", ms=30_001) is None
    say(rig, "c", "", direct=True)
    assert say(rig, "d", "@阿乙 你好", ms=200) is None
    assert say(rig, "e", "没问", ms=200) is None
    rig.app.backfill(ROOM, [Message("f", ALICE, "", rig.now[0], True)])
    assert say(rig, "g", "不用回答", ms=10) is None
    assert not rig.app.work_one()


def test_quiet_deadline_original_evidence_and_duplicate_recovery(joined):
    rig = joined
    run = say(rig, "intro", "帮我记一下", direct=True)
    follow = Message("value", ALICE, "我喜欢短句", rig.now[0]+500)
    rig.now[0] += 500
    assert rig.app.receive(ROOM, follow) == run
    rig.now[0] += QUIET_MS - 1
    rig.app = rig.reopen()
    assert rig.app.receive(ROOM, follow) == run
    assert rig.app.work_one() is None
    with pytest.raises(Rejected, match="source_conflict"):
        say(rig, "value", "篡改")
    rig.now[0] += 1
    bind(rig.app, ROOM, ALICE, "intro", {"action": "remember", "text": "我喜欢短句"})
    assert rig.app.work_one() == run
    assert not rig.model.calls and "记" in deliver(rig).text
    assert rig.app.memories(ROOM, ALICE)[0]["text"] == "我喜欢短句"
    with rig.app.store.read() as db:
        assert db.execute("SELECT source FROM fact_evidence").fetchone()[0] == "value"
        assert db.execute("SELECT count(*) FROM events WHERE request").fetchone()[0] == 2
    assert rig.app.memories(ROOM, ALICE)
    rig.app.exclude(ROOM, "value")
    assert not rig.app.memories(ROOM, ALICE)


@pytest.mark.parametrize("boundary", ["actor", "quote", "mention", "link", "long", "addressed_to_other"])
def test_explicit_boundaries_stop_unrelated_messages(joined, boundary):
    rig = joined
    run = say(rig, "intro", "第一条", direct=True)
    opts = {"actor": "bob"} if boundary == "actor" else {"reply": "prior"} if boundary == "quote" else {}
    text = {"long": "长"*280, "link": "https://example.org/page", "addressed_to_other": "@乙 你好"}.get(boundary, "第二条")
    other = say(rig, "another", text, ms=200, direct=boundary == "mention", **opts)
    assert run != other
    assert not say(rig, "later", "不归到第一条", ms=100) if boundary != "mention" else other is not None
    with rig.app.store.read() as db:
        r = db.execute("SELECT * FROM runs WHERE id=?", (run,)).fetchone()
        assert inputs(db, r)[0]["body"] == "第一条"


def test_at_quiet_deadline_later_words_cannot_join_an_unclaimed_request(joined):
    run = say(joined, "first", "你好", direct=True)
    assert say(joined, "last", "还有一件事", ms=QUIET_MS - 1) == run
    assert say(joined, "outside", "另一句话", ms=QUIET_MS) is None
    joined.model.replies = ["在听。"]
    assert joined.app.work_one() == run
    request = json.loads(joined.model.calls[0]["messages"][0]["content"])["request"]
    assert "还有一件事" in request and "另一句话" not in request


def test_hard_three_second_bound_replay_and_quoted_context(joined):
    rig = joined
    # Exercise the hard cap with a longer configured interval before hitting MAX_PARTS.
    rig.app.merge_ms = 800
    run = say(rig, "a", "解释一下", direct=True)
    for i in range(4):
        assert say(rig, str(i), f"补充{i}", ms=700) == run
    rig.now[0] += 199
    assert not rig.app.work_one()
    rig.now[0] += 1
    rig.model.replies = ["收到。"]
    assert rig.app.work_one() == run
    deliver(rig)
    say(rig, "ask", "刚才我说什么", direct=True)
    rig.now[0] += 800
    rig.model.replies = ["答复。"]
    rig.app.work_one()
    data = json.loads(rig.model.calls[-1]["messages"][0]["content"])
    assert "补充3" in data["turns"][-1]["question"]


def test_revocation_or_exclusion_during_collecting_cannot_authorize_a_merged_request(joined):
    rig = joined
    run = say(rig, "intro", "记住", direct=True)
    assert say(rig, "more", "我喜欢长句", ms=300) == run
    rig.app.exclude(ROOM, "more")
    rig.now[0] += QUIET_MS
    rig.app.work_one()
    assert not rig.model.calls and not rig.app.memories(ROOM, ALICE)
    assert rig.app.status(ROOM, ALICE, run)["state"] == "cancelled"
    assert not rig.app.delivery.claim(ROOM, "desk")
