"""Slice 3C. SQLite and worker threads are real, all group traffic is synthetic."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from wechat_agent.v3.app import Message, Scope
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.knowledge import indexing
from wechat_agent.v3.recollection import indexing as vectors
from wechat_agent.v3.recollection.sources import Sources

from .support import ALICE, ROOM
from .test_delegated_loop import day
from .test_grounded_memory import save


def say(r, key, text, speaker="云", *, at=None):
    r.now[0] += 1000
    return r.app.receive(ROOM, Message(key, "actor" + speaker, text, at or r.now[0], author=speaker))


def build(r, batch=8):
    statuses = []
    while len(statuses) < 12:
        val = indexing.advance(r.app.store, ROOM.key, batch=batch)
        if val == "idle":
            return statuses
        assert val == "batch"
        statuses.append(val)
    raise AssertionError("queue did not drain")


def query(r, term, **kw):
    with r.app.store.read() as db:
        through = db.execute("SELECT max(seq) FROM events").fetchone()[0]
        run = {"s": ROOM.key, "id": "run0", "actor": ALICE, "anchor": r.now[0], "revision": 1, "through_seq": through}
        return Sources(run).recall(db, dict(source="chat", query=term, **kw))


class Tiny:
    version = "synthetic-v1"
    dimension = 1

    def encode(self, values):
        return [b"x" if "采购" in value else b"n" for value in values]

    def scores(self, query, encoded):
        return [0.73 if value == b"x" else 0.2 for value in encoded]


OTHER = Scope(ROOM.account, "group", "other")
START = "显卡先看 A17、B24，预算 3200。"
CHANGE = "显卡 B24 更正为 C31，因为原型号缺货。"
FINAL = "显卡确认 A17 和 C31，D40 待定。"


@pytest.fixture
def room(trial):
    trial.app.native_read = replace(trial.app.native_read, actions=True)
    trial.app.set_skill(ROOM, "grounded_memory", enabled=True)
    return trial


def table(r, name, scope=ROOM):
    with r.app.store.read() as db:
        return db.execute(f"SELECT * FROM {name} WHERE s=?", (scope.key,)).fetchall()


def snapshot(r, **fields):
    with r.app.store.read() as db:
        through = db.execute("SELECT max(seq) FROM events WHERE s=?", (ROOM.key,)).fetchone()[0]
    return dict(
        {"s": ROOM.key, "actor": ALICE, "id": "task", "revision": 1, "anchor": r.now[0], "through_seq": through},
        **fields,
    )


def recall(r, reader, term="显卡", **kwargs):
    with r.app.store.read() as db:
        return reader.recall(db, {"source": "chat", **({"query": term} if term else {}), **kwargs})


def discussion(r, *, late=False):
    r.now[0] = day(21, 9)
    say(r, "obsolete", "显卡上周之前 X98", at=day(13))
    say(r, "start", START, "林", at=day(15))
    if not late:
        say(r, "changed", CHANGE, "岚", at=day(18))
    say(r, "final", FINAL, "桐", at=day(19))
    say(r, "other", "聚餐确认周六。", "安", at=day(19))
    say(r, "future", "显卡新消息 X99", at=day(21))


def stages(data):
    return [s["stage"] for topic in data.get("topics", ()) for s in topic["steps"]]


@pytest.mark.parametrize("watermark", ["pending", "partial", "indexed", "reopen"])
def test_x08_weekly_snapshot_originals_and_mixed_decision(room, watermark):
    discussion(room)
    if watermark == "partial":
        assert indexing.advance(room.app.store, ROOM.key, batch=3) == "batch"
    elif watermark != "pending":
        build(room)
    if watermark == "reopen":
        room.app = room.reopen(room.app.native_read)
    run = snapshot(room, job="weekly", bound_task={"start": day(14), "end": day(21)})
    data = recall(room, Sources(run))
    assert [i["text"] for i in data["items"]] == [START, CHANGE, FINAL]
    assert [i["speaker"] for i in data["items"]] == ["林", "岚", "桐"]
    assert stages(data) == ["proposal", "change", "conclusion", "open_item"]
    (card,) = data["topics"]
    assert card.get("raw_fallback", False) == (watermark in {"pending", "partial"})
    assert card["order"] == [i["ref"] for i in data["items"]]
    assert all(step["ref"] in card["order"] for step in card["steps"])
    assert "缺货" in card["steps"][1]["text"]
    assert card["steps"][2]["text"] == "显卡确认 A17 和 C31"
    assert card["steps"][3]["text"] == "D40 待定"
    assert not room.model.calls and not room.web.calls and not table(room, "memory_entries")


def test_late_correction_advances_version_without_replacing_a_later_conclusion(room):
    discussion(room, late=True)
    build(room, batch=1)
    before = Sources(snapshot(room, anchor=day(20)))
    old = recall(room, before)
    assert stages(old) == ["proposal", "conclusion", "open_item"]
    say(room, "changed", CHANGE, "岚", at=day(18))
    pending = query(room, "预算", end="2026-12-20")
    assert [i["text"] for i in pending["items"]] == [START, CHANGE, FINAL]
    assert pending["topics"][0]["raw_fallback"]
    assert build(room) == ["batch"]
    new = query(room, "预算", end="2026-12-20")
    assert new["topics"][0]["version"] != old["topics"][0]["version"]
    assert stages(new) == ["proposal", "change", "conclusion", "open_item"]
    assert recall(room, before)["topics"][0]["version"] == old["topics"][0]["version"]
    with room.app.store.read() as db:
        records = db.execute(
            "SELECT p.*,e.key,e.actor AS member,e.digest FROM topic_steps p JOIN events e "
            "ON e.seq=p.seq AND e.s=p.s ORDER BY e.at"
        ).fetchall()
        assert all(
            row["source_event_id"] == row["key"]
            and row["member"] == row["actor"]
            and row["version"] == row["digest"]
            for row in records
        )
        assert json.loads(next(row["steps"] for row in records if row["key"] == "final")) == [
            ["conclusion", 0, FINAL.index("，")],
            ["open_item", FINAL.index("D40"), len(FINAL) - 1],
        ]


@pytest.mark.parametrize("operation", ["disable", "archive", "grounded_memory", "memory"])
def test_sync_purge_and_no_backfill_or_cascade_to_another_group(room, operation):
    room.app.configure(OTHER, enabled=True)
    room.app.set_skill(OTHER, "grounded_memory", enabled=True)
    room.app.grant(OTHER, ALICE, {"history.read"})
    room.app.receive(OTHER, Message("same", "actor云", "别群显卡公告", room.now[0]))
    assert indexing.advance(room.app.store, OTHER.key) == "batch"
    say(room, "same", "本群显卡公告")
    build(room)
    assert "别群" not in str(query(room, "显卡"))
    assert table(room, "topic_fts")[0]["terms"] != table(room, "topic_fts", OTHER)[0]["terms"]
    if operation == "disable":
        room.app.configure(ROOM, enabled=False)
    else:
        room.app.set_skill(ROOM, operation, enabled=False)
    for name in ("topic_sources", "topic_steps", "topic_fts"):
        assert not table(room, name) and len(table(room, name, OTHER)) == 1
    if operation in ("archive", "disable"):
        with pytest.raises(Rejected):
            query(room, "显卡")
    if operation == "disable":
        room.app.configure(ROOM, enabled=True)
    else:
        room.app.set_skill(ROOM, operation, enabled=True)
    assert build(room) == [] and not table(room, "topic_fts")


def test_forgetting_linked_evidence_invalidates_postings_vectors_and_unindexed_fallback(room):
    room.app.history_encoder = Tiny()
    room.app.set_history_index(ROOM, mode="all")
    room.app.receive(ROOM, Message("source", ALICE, "喜欢喝红茶", room.now[0] - 300, author="知知"))
    say(room, "other", "周五喝绿茶", "林")
    build(room)
    assert vectors.advance(room.app.store, ROOM.key, room.app.history_encoder) == "batch"
    save(room, "consent", "记住我喜欢喝红茶")
    # Import a previously linked, ordinary attestation in addition to the explicit request.
    with room.app.store.write() as db:
        db.execute("INSERT INTO memory_entry_sources SELECT s,id,revision,'source','support' FROM memory_entries")
    assert query(room, "红茶")["items"]
    assert "忘掉" in save(room, "forget", "忘掉喝红茶", "forget")
    assert not query(room, "红茶")["items"]
    for name in ("topic_steps", "topic_fts", "text_vectors"):
        assert len(table(room, name)) == 1
    room.app = room.reopen(room.app.native_read)
    assert not query(room, "红茶")["items"] and query(room, "绿茶")["items"]
    assert not build(room)
    with room.app.store.read() as db:
        row = db.execute("SELECT body,excluded FROM events WHERE key='source'").fetchone()
        assert tuple(row) == ("喜欢喝红茶", 0)
