"""Reservation only. No archive job, extra inference or automatic reclassification."""
import sqlite3

import pytest

from wechat_agent.v3.contracts import Message, Scope

from .support import ALICE, ROOM, ask, deliver


def test_reserved_tables_are_additive_and_do_not_feed_old_readers(rig):
    s = ROOM.key
    ask(rig, "first", "记住我偏好短回复", {"action": "remember", "text": "我偏好短回复"})
    deliver(rig)
    before = rig.app.memories(ROOM, ALICE)
    assert len(before) == 1
    # Reproduce a v1 file with a real preference but none of the new tables.
    tables = ("memory_entry_sources", "memory_entries", "memory_episode_events",
              "memory_episodes", "memory_aliases", "memory_identities")
    with rig.app.store.write() as db:
        for name in tables:
            assert db.execute(f"SELECT count(*) FROM {name}").fetchone()[0] == 0
            db.execute(f"DROP TABLE {name}")
    restored = rig.reopen()
    assert restored.memories(ROOM, ALICE) == before
    with restored.store.write() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        for name in tables:
            assert db.execute(f"SELECT count(*) FROM {name}").fetchone()[0] == 0
        db.execute("INSERT INTO memory_identities VALUES(?,?)", (s, ALICE))
        db.execute("INSERT INTO memory_entries(s,id,revision,subject_wxid,drawer,value,source_event_id,created_at) "
                   "VALUES(?,'joke',1,?,'meme','限定群梗','first',?)", (s, ALICE, rig.now[0]))
    assert rig.reopen().memories(ROOM, ALICE) == before
    assert not rig.model.calls


def test_alias_ambiguity_and_scope_bound_sources(rig):
    s, other = ROOM.key, Scope(ROOM.account, "group", "other")
    rig.app.configure(other, enabled=True)
    rig.app.receive(other, Message("outside", ALICE, "群外消息", rig.now[0]))
    rig.app.receive(ROOM, Message("inside", ALICE, "本人称呼", rig.now[0]))
    with rig.app.store.write() as db:
        db.executemany("INSERT INTO memory_identities VALUES(?,?)", [(s, ALICE), (s, "bob"), (other.key, ALICE)])
        alias = ("INSERT INTO memory_aliases(s,wxid,kind,name,lookup,valid_from,source_event_id) "
                 "VALUES(?,?,'confirmed','小陈','小陈',1,?)")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(alias, (s, ALICE, "outside"))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(alias, (s, ALICE, None))
        db.execute(alias, (s, ALICE, "inside"))
        db.execute("INSERT INTO memory_aliases(s,wxid,kind,name,lookup,valid_from) "
                   "VALUES(?,'bob','card','小陈','小陈',1)", (s,))
        matches = db.execute("SELECT wxid FROM memory_aliases WHERE s=? AND lookup='小陈'", (s,))
        assert {row[0] for row in matches} == {ALICE, "bob"}
        db.execute("INSERT INTO memory_episodes(s,id,revision,start_at,end_at,through_seq,summary) "
                   "VALUES(?,'weekend',1,1,2,2,'周日聚餐')", (s,))
        link = "INSERT INTO memory_episode_events VALUES(?,'weekend',1,?,'decision')"
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(link, (s, "outside"))
        db.execute(link, (s, "inside"))


def test_multiple_claims_one_source_ttl_and_replacement_chain(rig):
    s = ROOM.key
    rig.app.receive(ROOM, Message("e1", ALICE, "我喜欢茶，周末可能去爬山", rig.now[0]))
    rig.app.receive(ROOM, Message("e2", ALICE, "那天开个玩笑，别当真", rig.now[0]))
    with rig.app.store.write() as db:
        db.execute("INSERT INTO memory_identities VALUES(?,?)", (s, ALICE))
        insert = ("INSERT INTO memory_entries(s,id,revision,replaces_revision,subject_wxid,drawer,value,"
                  "source_event_id,created_at,expires_at) VALUES(?,?,?,?,'alice',?,?,?,100,?)")
        for drawer, expiry in [("opinion", None), ("tentative", None), ("tentative", 100), ("tentative", "later")]:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(insert, (s, "bad", 1, None, drawer, "无效", "e1", expiry))
        db.execute(insert, (s, "tea", 1, None, "fact", "喜欢茶", "e1", None))
        db.execute(insert, (s, "plan", 1, None, "tentative", "可能爬山", "e1", 200))
        for entry in ("tea", "plan"):
            db.execute("INSERT INTO memory_entry_sources VALUES(?,?,1,'e2','context')", (s, entry))
        newer = (s, "plan", 2, 1, "meme", "爬山的玩笑", "e2", None)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, newer)
        db.execute("UPDATE memory_entries SET state='superseded' WHERE s=? AND id='plan'", (s,))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, (s, "plan", 3, 2, "meme", "跳过版本", "e2", None))
        db.execute(insert, newer)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
