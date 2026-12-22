"""O02. Use the public V2 schema for a disposable source. Neither rehearsal starts a worker."""

import sqlite3
from contextlib import closing, contextmanager
from hashlib import sha256

import pytest

from adapters.windows_wechat.v3.messages import source_key
from evals.v3.scenarios import FRIDAY
from wechat_agent.core.scheduler import fire_due_reminders
from wechat_agent.storage.db import Database
from wechat_agent.v3 import backup
from wechat_agent.v3.contracts import Rejected, Scope
from wechat_agent.v3.persistence.storage import Store
from wechat_agent.v3.scheduling.calendar import stamp

from .support import ALICE, ROOM

T = stamp(FRIDAY)
SEC = T // 1000
PEER = ROOM.peer
OLD = "group:" + PEER
OTHER = Scope("account", "group", "other")


def add(db, eid, server, text, *, ref="", actor=ALICE, account=ROOM.account, kind="text", path="", scope=OLD):
    db.execute(
        "INSERT INTO inbound_events(event_id,scope_id,received_at,account_id,server_msg_id) VALUES(?,?,?,?,?)",
        (eid, scope, SEC - 1, account, server),
    )
    db.execute(
        "INSERT INTO normalized_messages(event_id,scope_id,account_id,server_msg_id,sender_id,sender_name,"
        "msg_type,content,refer_svrid,media_path,source_time,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (eid, scope, account, server, actor, "群友", kind, text, ref, path, SEC - 50, SEC - 1),
    )


@pytest.fixture
def legacy(tmp_path):
    old = tmp_path / "old.db"
    with closing(Database(old)) as source:
        with source.transaction() as db:
            db.executemany(
                "INSERT INTO scopes(scope_id,scope_type,conversation_id,enabled,persona,updated_at) "
                "VALUES(?,'group',?,1,?,?)",
                [(OLD, PEER, "demo", SEC), ("group:other", "other", "", SEC)],
            )
            add(db, "a", "100", "我喜欢简洁")
            add(db, "b", "101", "好的", ref="100", kind="quote", actor="bob")
            add(db, "c", "102", "我喜欢长句")
            add(db, "d", "103", "只出现在别群", scope="group:other")
            db.execute(
                "INSERT INTO known_members(scope_id,user_id,display_name,last_seen_at) VALUES(?,?,?,?)",
                (OLD, ALICE, "群友", SEC - 1),
            )
            db.execute(
                "INSERT INTO member_grants VALUES(?,?,?,?,?)", (OLD, ALICE, "repeat_reminder", "owner", SEC - 10)
            )
            db.execute("INSERT INTO forgotten_sources VALUES(?,?,?)", (OLD, "c", SEC))
            db.executemany(
                "INSERT INTO memory_items(scope_id,subject_id,category,content,source_event_id,"
                "created_at,updated_at) VALUES(?,?,'member_trait',?,?,?,?)",
                [
                    (OLD, ALICE, text, event, SEC - 5, SEC - 5)
                    for text, event in [("喜欢简洁", "a"), ("喜欢长句", "c"), ("无来源", "z"), ("只出现在别群", "d")]
                ],
            )
            db.execute(
                "INSERT INTO group_messages(scope_id,event_id,sender_id,sender_name,content,created_at)"
                " VALUES(?,?,'alice','群友','旧缓存内容',?)",
                (OLD, "a", SEC - 1),
            )
            db.execute(
                "INSERT INTO group_quotes(scope_id,author_id,author_name,content,saved_by_id,saved_by_name,"
                "created_at) VALUES(?,'bob','群友','好的','alice','群友',?)",
                (OLD, SEC),
            )
        yield old, source


@contextmanager
def imported(legacy, *, scopes=(ROOM,), name="review", **kw):
    from wechat_agent.v3.handoff import prepare

    old, _source = legacy
    path = old.parent / name
    receipt = prepare(old, path, scopes=scopes, now=T, **kw)
    assert not (path / "v3.sqlite3").exists()
    with pytest.raises(Rejected, match="isolated"):
        Store(path)
    with backup.inspect(path, expected=receipt["seal"]) as db:
        db.row_factory = sqlite3.Row
        yield db, receipt


def rows(db, stmt, args=()):
    return [tuple(r) for r in db.execute(stmt, args)]


def test_select_only_one_account_and_import_references_after_tombstones(legacy):
    old, source = legacy
    before = sha256(old.read_bytes()).digest()
    roles = {"demo": {"name": "示例角色", "style": "简短", "voice": "approved"}}
    with imported(legacy, personas=roles, quotes={(OLD, 1): "b"}) as (db, receipt):
        assert rows(db, "SELECT s FROM scopes") == [(ROOM.key,)]
        assert rows(db, "SELECT name,style,voice FROM personas") == [("示例角色", "简短", "approved")]
        assert rows(db, "SELECT actor,capability FROM grants") == [(ALICE, "schedule.repeat")]
        assert rows(db, "SELECT key,reply_to,excluded,origin FROM events ORDER BY seq") == [
            (source_key("100"), "", 0, "history"),
            (source_key("101"), source_key("100"), 0, "history"),
            (source_key("102"), "", 1, "history"),
        ]
        assert rows(db, "SELECT subject,text FROM facts WHERE active") == [(ALICE, "喜欢简洁")]
        assert rows(db, "SELECT source,custom FROM quotes") == [(source_key("101"), "")]
        assert not rows(db, "SELECT * FROM runs") and not rows(db, "SELECT * FROM outbox")
        assert rows(db, "SELECT count(*) FROM migration_sources WHERE source_table='memory_items'") == [(4,)]
        assert receipt["held"] >= 2
        assert "喜欢" not in str(receipt) and ALICE not in str(receipt)
        assert not any("只出现在别群" in line for line in db.iterdump())
    assert before == sha256(old.read_bytes()).digest()
    with source.transaction() as db:
        assert db.execute("SELECT count(*) FROM memory_items").fetchone()[0] == 4


def test_mixed_accounts_or_unverified_identity_cannot_be_bound_by_name(legacy):
    from wechat_agent.v3.handoff import prepare

    old, source = legacy
    bad = old.parent / "bad"
    for fake in (Scope("other", "group", PEER), Scope(ROOM.account, "dm", PEER)):
        with pytest.raises(Rejected, match="binding"):
            prepare(old, bad, scopes=[fake], now=T)
        assert not bad.exists()
    with source.transaction() as db:
        add(db, "mixed", "200", "同名异号", account="wrong")
    with pytest.raises(Rejected, match="binding"):
        prepare(old, bad, scopes=[ROOM], now=T)
    assert not bad.exists()


def test_no_text_dedup_or_silent_substitution_of_unverified_quotes(legacy):
    _old, source = legacy
    with source.transaction() as db:
        add(db, "equal", "112", "好的", actor="bob")
        add(db, "bad", "", "缺失可靠来源")
        add(db, "bad-ref", "113", "引用其他群", ref="103")
    with imported(legacy) as (db, _):
        assert rows(db, "SELECT count(*) FROM events WHERE body='好的'") == [(2,)]
        assert not rows(db, "SELECT * FROM quotes")
        assert not rows(db, "SELECT * FROM events WHERE body='缺失可靠来源'")
        assert not rows(db, "SELECT reply_to FROM events WHERE body='引用其他群' AND reply_to!=''")
        assert rows(db, "SELECT count(*) FROM migration_sources WHERE outcome LIKE 'held:%'")[0][0] >= 3


def test_reference_to_later_insert_and_raw_only_message_in_read_only_history(legacy):
    _old, source = legacy
    with source.transaction() as db:
        add(db, "reply", "114", "引用已接收但稍后落库的消息", ref="115")
        add(db, "late", "115", "旧原文")
        db.execute(
            "INSERT INTO inbound_events(event_id,scope_id,received_at,account_id,server_msg_id)"
            " VALUES('archive',?,?,?,'123')",
            (OLD, SEC, ROOM.account),
        )
        db.execute(
            "INSERT INTO group_messages(scope_id,event_id,sender_id,sender_name,content,created_at)"
            " VALUES(?,'archive','alice','群友','补录',?)",
            (OLD, SEC),
        )
        db.execute("UPDATE scopes SET enabled=0 WHERE scope_id=?", (OLD,))
    with imported(legacy) as (db, _receipt):
        assert rows(db, "SELECT reply_to FROM events WHERE key=?", (source_key("114"),)) == [(source_key("115"),)]
        assert rows(db, "SELECT body,origin FROM events WHERE key=?", (source_key("123"),)) == [("补录", "history")]
        assert rows(db, "SELECT enabled FROM scopes") == [(0,)]
        assert not rows(db, "SELECT * FROM personas")


def test_any_forgotten_alias_is_excluded_before_learning_and_conflicts_abort(legacy):
    old, source = legacy
    with source.transaction() as db:
        add(db, "alias", "100", "我喜欢简洁")
        db.execute("INSERT INTO forgotten_sources VALUES(?,?,?)", (OLD, "alias", SEC))
    with imported(legacy) as (db, _):
        assert not rows(db, "SELECT * FROM facts")
        assert rows(db, "SELECT excluded FROM events WHERE key=?", (source_key("100"),)) == [(1,)]
    with source.transaction() as db:
        db.execute("UPDATE normalized_messages SET content='重号' WHERE event_id='alias'")
    with pytest.raises(Rejected, match="source_conflict"), imported(legacy, name="conflicted"):
        pass
    assert not (old.parent / "conflicted").exists()


def test_excluded_sources_with_only_a_raw_stable_id_cover_aliases(legacy):
    _old, source = legacy
    with source.transaction() as db:
        db.execute(
            "INSERT INTO inbound_events(event_id,scope_id,received_at,account_id,server_msg_id)"
            " VALUES('alias',?,?,?,'100')",
            (OLD, SEC, ROOM.account),
        )
        db.execute("INSERT INTO forgotten_sources VALUES(?,?,?)", (OLD, "alias", SEC))
    with imported(legacy) as (db, _):
        assert not rows(db, "SELECT * FROM facts")
        assert rows(db, "SELECT excluded FROM events WHERE key=?", (source_key("100"),)) == [(1,)]


def test_only_grounded_and_authorized_group_notes_survive(legacy):
    _old, source = legacy
    with source.transaction() as db:
        add(db, "note", "111", "记一下每周出刊")
        db.execute(
            "INSERT INTO memory_items(scope_id,subject_id,category,content,source_event_id,"
            "created_at,updated_at) VALUES(?,?,'group_culture','每周出刊','note',?,?)",
            (OLD, PEER, SEC, SEC),
        )
        db.execute("INSERT INTO member_grants VALUES(?,?,?,?,?)", (OLD, ALICE, "group_mod", "owner", SEC))
        db.execute("INSERT INTO member_grants VALUES(?,?,?,?,?)", (OLD, "bob", "unsafe", "owner", SEC))
    with imported(legacy) as (db, _):
        assert rows(db, "SELECT text FROM facts WHERE shared") == [("每周出刊",)]
        assert set(rows(db, "SELECT actor,capability FROM grants")) == {
            (ALICE, cap) for cap in ("memory.manage", "quotes.manage", "schedule.repeat")
        }
    with source.transaction() as db:
        db.execute("DELETE FROM member_grants WHERE capability='group_mod'")
    with imported(legacy, name="revoked") as (db, _):
        assert not rows(db, "SELECT * FROM facts WHERE shared")


def test_paused_evolution_and_removed_games_stay_only_in_the_old_archive(legacy):
    from wechat_agent.v3.host.actions import Registry

    _old, source = legacy
    with source.transaction() as db:
        db.execute(
            "INSERT INTO soup_games(scope_id,title,surface,truth,hint,started_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            (OLD, "旧题名", "旧题面", "旧题底", "旧提示", SEC, SEC),
        )
        db.execute(
            "INSERT INTO evolution_drafts(draft_id,fingerprint,scope_id,classification,title,summary,"
            "created_at,updated_at) VALUES('draft','hash',?,'feature','历史草稿','不应注入',?,?)",
            (OLD, SEC, SEC),
        )
    with imported(legacy) as (db, _):
        assert set(rows(db, "SELECT source_table FROM migration_sources WHERE outcome='archived'")) == {
            ("soup_games",),
            ("evolution_drafts",),
        }
        assert not any("旧题底" in line or "不应注入" in line for line in db.iterdump())
        assert not rows(db, "SELECT * FROM jobs") and not rows(db, "SELECT * FROM outbox")
    registry = Registry()
    assert not {"rsi", "turtle_soup", "evolution", "diagnosis", "feedback"}.intersection(
        set(registry.handlers) | set(registry.actions)
    )
    with source.transaction() as db:
        assert rows(db, "SELECT truth FROM soup_games") == [("旧题底",)]
        assert rows(db, "SELECT title,github_issue_number FROM evolution_drafts") == [("历史草稿", 0)]


def add_job(db, text="发月报", spec="daily", at=SEC + 60, owner=ALICE, state="active"):
    rid = db.execute(
        "INSERT INTO reminders(scope_id,conversation_id,creator_id,content,trigger_at,repeat_spec,status,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (OLD, PEER, owner, text, at, spec, state, SEC - 86400, SEC - 86400),
    ).lastrowid
    db.execute("INSERT INTO reminder_requests VALUES(?,?)", ("req-" + str(rid), rid))
    return rid


def seed_deliveries(source):
    phases = ["sent", "inflight", "inflight", "uncertain", "pending", "pending"]
    with source.transaction() as db:
        for i in range(len(phases)):
            add_job(db, text=f"提醒{i}", at=SEC - 60)
    ids = fire_due_reminders(source, now=SEC - 30)
    assert len(ids) == len(phases)
    with source.transaction() as db:
        for i, (key, status) in enumerate(zip(ids, phases)):
            db.execute(
                "UPDATE outbound_commands SET status=?,attempts=?,delivery_started=?,attempt_id=? WHERE command_id=?",
                (status, 0 if i == 4 else 1, int(i != 2), "attempt-" + str(i), key),
            )
        db.execute("INSERT INTO outbound_senders VALUES(?,?,?,?)", (ids[0], "account", "机器人", "demo"))
        db.execute("INSERT INTO voice_deliveries VALUES(?,?,?,?)", (ids[1], OLD, "b", 1))
        db.execute(
            "INSERT INTO inbox_tasks(task_id,event_id,scope_id,payload_json,status,created_at,updated_at)"
            " VALUES('task','b',?,'{}','running',?,?)",
            (OLD, SEC - 60, SEC - 30),
        )
    return ids
