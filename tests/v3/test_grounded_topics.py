"""Public discussions are queried as dated testimony. No topic link can authorize a fact."""

from __future__ import annotations

from dataclasses import replace

import pytest

from wechat_agent.v3.app import Message
from wechat_agent.v3.knowledge import indexing
from wechat_agent.v3.recollection.sources import Sources

from .support import ALICE, ROOM
from .test_recollection import ask


@pytest.fixture
def group(trial):
    trial.app.native_read = replace(trial.app.native_read, actions=True)
    trial.app.set_skill(ROOM, "grounded_memory", enabled=True)
    return trial


def say(r, key, text, speaker="云", *, reply_to="", delta=1000, kind="text", at=None):
    r.now[0] += delta
    return r.app.receive(
        ROOM,
        Message(
            key,
            "actor" + speaker,
            text,
            at if at is not None else r.now[0],
            author=speaker,
            reply_to=reply_to,
            kind=kind,
        ),
    )


def build(r, batch=8):
    statuses = []
    while len(statuses) < 12:
        val = indexing.advance(r.app.store, ROOM.key, batch=batch)
        if val == "idle":
            return statuses
        assert val == "batch"
        statuses.append(val)
    raise AssertionError("queue did not drain")


def counts(r):
    with r.app.store.read() as db:
        return tuple(
            db.execute("SELECT count(*) FROM " + table).fetchone()[0]
            for table in ("topic_sources", "topic_links", "memory_entries")
        )


def query(r, term, **kw):
    with r.app.store.read() as db:
        through = db.execute("SELECT max(seq) FROM events").fetchone()[0]
        run = {
            "s": ROOM.key,
            "id": "run0",
            "actor": ALICE,
            "anchor": r.now[0],
            "revision": 1,
            "through_seq": through,
        }
        return Sources(run).recall(db, dict(source="chat", query=term, **kw))


def seed(r):
    say(r, "event-a", "松林徒步提议周六出发，老码头集合。", "陈")
    say(r, "event-z", "周末聚餐建议去广场南边。", "丁")
    say(r, "event-b", "松林徒步改成周日上午，周六有雨。", "岚")
    say(r, "event-y", "周末聚餐最后定在北厅。", "丙")
    say(r, "event-c", "松林徒步最终确认周日九点，西门见。", "安")


def test_background_topics_link_a_whole_discussion_but_never_promote_to_fact(group):
    r = group
    seed(r)
    assert counts(r) == (5, 0, 0)
    assert len(build(r, batch=2)) == 3
    assert counts(r)[1] >= 3 and counts(r)[2] == 0
    data = ask(r, "码头")
    assert [x["speaker"] for x in data["items"]] == ["陈", "岚", "安"]
    assert [x["stage"] for x in data["items"]] == ["proposal", "change", "statement"]
    refs = [item["ref"] for item in data["items"]]
    assert data["topics"][0]["order"] == refs
    assert {x["basis"] for x in data["topics"][0]["links"]} == {"near_topic"}
    assert "event-" not in str(data) and "actor安" not in str(data)
    assert "聚餐" not in str(data)
    assert not r.app.memories(ROOM, ALICE) and not r.app.memories(ROOM, ALICE, shared=True)


def test_ordinary_quotes_use_original_author_and_report_disagreement(group):
    r = group
    say(r, "a", "建议发布日定在周四", "陈")
    say(r, "b", "改到下周五吧", "岚", reply_to="a")
    say(r, "c", "确认周五", "安", reply_to="b")
    say(r, "d", "取消，另议。", "安", reply_to="c")
    build(r)
    data = query(r, "周五")
    assert data["items"][-1]["stage"] == "withdrawal"
    assert data["topics"][0]["order"] == [item["ref"] for item in data["items"]]
    assert all(e["basis"] == "reply" for e in data["topics"][0]["links"])
    r.app.exclude(ROOM, "c")
    data = query(r, "取消")
    assert "确认周五" not in str(data)
    assert data["items"][0]["chain_incomplete"] is True


def test_manual_relations_honor_every_endpoint_visibility(group):
    r = group
    say(r, "a", "提议南风活动改期", "陈")
    say(r, "b", "倾向下个月", "岚")
    say(r, "c", "那就二十号", "安")
    r.app.grant(ROOM, ALICE, {"memory.manage", "history.read"})
    r.app.link_evidence(ROOM, ALICE, "a", "b", "superseded")
    r.app.link_evidence(ROOM, ALICE, "b", "c", "confirmed")
    data = query(r, "南风")
    assert [i["speaker"] for i in data["items"]] == ["陈", "岚", "安"]
    assert [l["basis"] for l in data["topics"][0]["links"]] == ["superseded", "confirmed"]
    assert "那就二十号" not in str(query(r, "南风", speaker="陈"))
    r.app.exclude(ROOM, "b")
    assert "那就二十号" not in str(query(r, "南风"))


@pytest.mark.parametrize("kind", ["self", "stickers", "repeated", "laughs", "out_of_window"])
def test_reaction_window_can_only_downgrade_a_statement(group, kind):
    r = group
    body = "小程确认要去火星种菜"
    say(r, "fact", body)
    if kind == "self":
        say(r, "retract", "开玩笑，别当真", reply_to="fact")
    elif kind == "stickers":
        for i in range(2):
            say(r, str(i), "[动画表情]", str(i), kind="sticker")
    elif kind == "repeated":
        for i in range(2):
            say(r, str(i), body, str(i))
    else:
        for i in range(2):
            say(r, str(i), "哈哈", str(i), delta=200_000 if kind == "out_of_window" else 1000)
    node = query(r, "火星")["items"][0]
    expected = {"self": "self_disavowal", "out_of_window": None}.get(kind, "group_reaction")
    assert node.get("context_warning") == expected
    assert counts(r)[2] == 0


def test_author_filter_snapshot_and_reset_never_expand_hidden_links(group):
    r = group
    seed(r)
    build(r)
    assert [i["speaker"] for i in query(r, "码头", speaker="陈")["items"]] == ["陈"]
    with r.app.store.read() as db:
        seq = db.execute("SELECT seq FROM events WHERE key='event-a'").fetchone()[0]
        run = {
            "s": ROOM.key,
            "id": "run0",
            "actor": ALICE,
            "anchor": r.now[0],
            "revision": 1,
            "through_seq": seq,
        }
        result = Sources(run).recall(db, {"source": "chat", "query": "码头"})
        assert [x["speaker"] for x in result["items"]] == ["陈"] and "topics" not in result
    with r.app.store.write() as db:
        db.execute("INSERT INTO conversation_resets VALUES(?,?,?)", (ROOM.key, ALICE, seq))
    assert "码头" not in str(query(r, "松林徒步"))


@pytest.mark.parametrize("switch", ["archive", "memory", "grounded_memory", "scope"])
def test_disable_purges_index_and_reenable_never_implies_history_backfill(group, switch):
    r = group
    seed(r)
    build(r)
    if switch == "scope":
        r.app.configure(ROOM, enabled=False)
        r.app.configure(ROOM, enabled=True)
    else:
        r.app.set_skill(ROOM, switch, enabled=False)
        r.app.set_skill(ROOM, switch, enabled=True)
    assert counts(r) == (0, 0, 0) and build(r) == []


def test_late_correction_is_sorted_by_occurrence_and_resumed_by_sequence(group):
    r = group
    say(r, "a", "萤火计划提议周一，进行访谈。", "芊")
    say(r, "c", "萤火计划确认周三回访。", "陈", delta=60_000)
    build(r)
    say(r, "b", "萤火计划改为周三。", "苏", at=r.now[0] - 20_000)
    assert len(build(r)) == 1
    result = query(r, "访谈")
    assert [x["speaker"] for x in result["items"]] == ["芊", "苏", "陈"]
    assert result["items"][-1]["stage"] == "statement"


def test_live_opt_in_does_not_project_backfills_or_direct_requests(group):
    r = group
    r.app.backfill(ROOM, [Message("past", "x", "历史分享", r.now[0] - 1000, author="志")])
    say(r, "live", "公开群聊")
    r.app.receive(ROOM, Message("ask", ALICE, "本人偏好", r.now[0], True))
    assert counts(r) == (1, 0, 0)


def test_projection_can_be_deleted_between_prepare_and_write(group, monkeypatch):
    r = group
    seed(r)
    original = indexing._prepare

    def interrupted(db, s, rows):
        updates = original(db, s, rows)
        r.app.exclude(ROOM, "event-c")
        return updates

    monkeypatch.setattr(indexing, "_prepare", interrupted)
    build(r)
    assert counts(r)[0] == 4
    assert "西门" not in str(query(r, "码头"))


@pytest.mark.parametrize("withdraw,hidden", [(False, False), (True, False), (True, True)])
def test_a_discovered_decision_must_expose_its_later_withdrawal(group, withdraw, hidden):
    from evals.v3.journeys.topics import CHANGE, DECISION, MEAL, NOISE, RETRACTION, seed

    r = group
    seed(r.app, ROOM, r.now, withdraw=withdraw, exclude=hidden)
    value = query(r, "老码头")
    assert MEAL not in str(value) and NOISE not in str(value) and CHANGE in str(value)
    assert (DECISION in str(value)) == (not hidden)
    assert (RETRACTION in str(value)) == (withdraw and not hidden)
    if withdraw and not hidden:
        assert value["items"][-1]["stage"] == "withdrawal"
