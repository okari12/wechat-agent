"""Slice 3C. SQLite and worker threads are real, all group traffic is synthetic."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from threading import Event
from time import monotonic, sleep

import pytest

from wechat_agent.v3.app import Message, Scope
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.knowledge import indexing
from wechat_agent.v3.recollection import indexing as vectors
from wechat_agent.v3.recollection import search
from wechat_agent.v3.recollection.sources import Sources
from wechat_agent.v3.recollection.terms import probes
from wechat_agent.v3.service import workers

from .native_support import receive
from .support import ALICE, ROOM, SYNTHETIC_MEMBER, deliver
from .test_delegated_loop import day
from .test_grounded_memory import save
from .test_grounded_topics import build, query, say
from .test_recollection import ask
from .test_semantic_history import Tiny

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
        {
            "s": ROOM.key,
            "actor": ALICE,
            "id": "task",
            "revision": 1,
            "anchor": r.now[0],
            "through_seq": through,
        },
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
    r = room
    discussion(r)
    if watermark == "partial":
        assert indexing.advance(r.app.store, ROOM.key, batch=3) == "batch"
    elif watermark != "pending":
        build(r)
    if watermark == "reopen":
        r.app = r.reopen(r.app.native_read)
    run = snapshot(r, job="weekly", bound_task={"start": day(14), "end": day(21)})
    data = recall(r, Sources(run))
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
    assert not r.model.calls and not r.web.calls and not table(r, "memory_entries")


def test_native_recall_reaches_across_days_and_returns_only_matching_steps(room):
    r = room
    discussion(r)
    build(r)
    data = ask(r, "预算", start="2026-12-14", end="2026-12-20")
    assert [i["text"] for i in data["items"]] == [START, CHANGE, FINAL]
    assert "X98" not in str(data) and "X99" not in str(data)
    assert "actor林" not in str(data)
    assert stages(data)[-2:] == ["conclusion", "open_item"]


def test_late_correction_advances_version_without_replacing_a_later_conclusion(room):
    r = room
    discussion(r, late=True)
    build(r, batch=1)
    before = Sources(snapshot(r, anchor=day(20)))
    old = recall(r, before)
    assert stages(old) == ["proposal", "conclusion", "open_item"]
    say(r, "changed", CHANGE, "岚", at=day(18))
    pending = query(r, "预算", end="2026-12-20")
    assert [i["text"] for i in pending["items"]] == [START, CHANGE, FINAL]
    assert pending["topics"][0]["raw_fallback"]
    assert build(r) == ["batch"]
    new = query(r, "预算", end="2026-12-20")
    assert new["topics"][0]["version"] != old["topics"][0]["version"]
    assert stages(new) == ["proposal", "change", "conclusion", "open_item"]
    assert recall(r, before)["topics"][0]["version"] == old["topics"][0]["version"]
    with r.app.store.read() as db:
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


@pytest.mark.parametrize(
    ("body", "term"),
    [
        ("显卡采购计划终于确定。", "显卡采购"),
        ("询价 RTX5090 显卡", "rtx 5090"),
        ("采购报价 RTX 5090", "5090"),
        ("学校采购 ECMAScript 书籍", "script"),
        ("天气预报明天有雨", "气"),
        ("工作站型号 mX90", "MX90"),
    ],
)
def test_chinese_and_mixed_fts_really_uses_durable_index(room, body, term, monkeypatch):
    r = room
    say(r, "orig", body)
    for n in range(14):
        say(r, f"other{n}", f"下午去散步 {n}")
    build(r)
    with r.app.store.read() as db:
        if clause := probes(ROOM.key, term):
            hit = db.execute(
                "SELECT rowid,terms FROM topic_fts WHERE s=? AND topic_fts MATCH ?", (ROOM.key, clause)
            ).fetchall()
            assert len(hit) == 1 and term not in hit[0][1] and body not in hit[0][1]
    scanned = []
    original = search._scan

    def capture(*args):
        rows, older = original(*args)
        scanned.append(len(rows))
        return rows, older

    monkeypatch.setattr(search, "_scan", capture)
    monkeypatch.setattr(search, "candidates", lambda *_: pytest.fail("rebuilt transient index"))
    assert [i["text"] for i in query(r, term)["items"]] == [body]
    assert scanned == ([1] if clause else [15])


def test_fts_is_only_a_candidate_and_old_refs_are_not_authority(room):
    r = room
    say(r, "real", "竹园改期通知", "岚")
    say(r, "nothing", "静夜看月亮")
    build(r)
    reader = Sources(snapshot(r))
    ref = recall(r, reader, "竹园")["items"][0]["ref"]
    with r.app.store.write() as db:
        db.execute("UPDATE topic_fts SET terms=(SELECT terms FROM topic_fts WHERE rowid=1) WHERE rowid=2")
        db.execute("UPDATE topic_steps SET steps=? WHERE seq=1", ('[["conclusion",0,5]]',))
    data = query(r, "竹园")
    assert [item["text"] for item in data["items"]] == ["竹园改期通知"]
    assert "conclusion" not in stages(data)
    r.app.exclude(ROOM, "real")
    assert not recall(r, reader, "", ref=ref)["items"]
    assert not query(r, "竹园")["items"]
    assert len(table(r, "topic_fts")) == len(table(r, "topic_steps")) == 1


def test_uncovered_long_body_and_unindexed_backfill_remain_searchable(room):
    r = room
    say(r, "large", "很长" * 1300 + "跨周样机交付日期")
    r.app.backfill(ROOM, [Message("import", "x", "进口样机备件", r.now[0] - 1000)])
    build(r)
    say(r, "indexed", "新产品无需测试")
    build(r)
    say(r, "pending", "样机还没发出。")
    assert len(table(r, "topic_fts")) == 1
    items = query(r, "样机")["items"]
    assert len(items) == 3 and all("样机" in i["text"] for i in items)


@pytest.mark.parametrize("operation", ["disable", "archive", "grounded_memory", "memory"])
def test_sync_purge_and_no_backfill_or_cascade_to_another_group(room, operation):
    r = room
    r.app.configure(OTHER, enabled=True)
    r.app.set_skill(OTHER, "grounded_memory", enabled=True)
    r.app.grant(OTHER, ALICE, {"history.read"})
    r.app.receive(OTHER, Message("same", "actor云", "别群显卡公告", r.now[0]))
    assert indexing.advance(r.app.store, OTHER.key) == "batch"
    say(r, "same", "本群显卡公告")
    build(r)
    assert "别群" not in str(query(r, "显卡"))
    assert table(r, "topic_fts")[0]["terms"] != table(r, "topic_fts", OTHER)[0]["terms"]
    if operation == "disable":
        r.app.configure(ROOM, enabled=False)
    else:
        r.app.set_skill(ROOM, operation, enabled=False)
    for name in ("topic_sources", "topic_steps", "topic_fts"):
        assert not table(r, name) and len(table(r, name, OTHER)) == 1
    if operation in ("archive", "disable"):
        with pytest.raises(Rejected):
            query(r, "显卡")
    if operation == "disable":
        r.app.configure(ROOM, enabled=True)
    else:
        r.app.set_skill(ROOM, operation, enabled=True)
    assert build(r) == [] and not table(r, "topic_fts")


@pytest.mark.parametrize("hidden", ["viewer", "publisher", "speaker", "time", "through", "archive", "grant"])
def test_old_cursor_and_fresh_recall_enforce_current_timeline(room, hidden):
    r = room
    say(r, "old", "航天展提议周六", "唐")
    build(r)
    reader = Sources(snapshot(r))
    ref = recall(r, reader, "航天展")["items"][0]["ref"]
    if hidden in ("viewer", "publisher"):
        who = ALICE if hidden == "viewer" else "actor唐"
        with r.app.store.write() as db:
            db.execute("INSERT INTO conversation_resets SELECT s,?,seq FROM events WHERE key='old'", (who,))
    if hidden in ("archive", "grant"):
        if hidden == "grant":
            r.app.grant(ROOM, ALICE, set(), denied={"history.read"})
        else:
            r.app.set_skill(ROOM, "archive", enabled=False)
        with pytest.raises(Rejected):
            recall(r, reader, "", ref=ref)
        return
    say(r, "new", "航天展改到周日", "李", reply_to="old")
    build(r)
    if hidden == "through":
        result = recall(r, reader, "航天展")
        assert [i["speaker"] for i in result["items"]] == ["唐"]
    elif hidden == "time":
        result = recall(r, Sources(snapshot(r, anchor=r.now[0] - 500)), "航天展")
        assert [i["speaker"] for i in result["items"]] == ["唐"]
    else:
        if hidden != "speaker":
            assert not recall(r, reader, "", ref=ref)["items"]
        result = query(r, "航天展", **{"speaker": "李"} if hidden == "speaker" else {})
        assert [i["speaker"] for i in result["items"]] == ["李"]
        assert result["items"][0]["chain_incomplete"] and "周六" not in str(result)
    if hidden == "viewer":
        r.app.grant(ROOM, "actor唐", {"history.read"})
        other = Sources(snapshot(r, actor="actor唐"))
        assert "周六" in str(recall(r, other, "航天展"))
    if hidden == "publisher":
        assert len(table(r, "topic_fts")) == 1


@pytest.mark.parametrize("reply", ["我没说过，别当真", "我没有同意", "刚才是开玩笑的"])
def test_late_self_disavowal_suppresses_confirmation_outside_reaction_window(room, reply):
    r = room
    say(r, "first", "远足提议去松林", "安")
    say(r, "then", "确认周六去松林", "程", reply_to="first")
    build(r)
    assert "conclusion" in stages(query(r, "远足"))
    say(r, "veto", reply, "程", reply_to="then", delta=900000)
    data = query(r, "远足")
    assert "conclusion" not in stages(data)
    assert data["items"][1]["context_warning"] == "self_disavowal"
    assert "retracted" in stages(data)
    assert not table(r, "memory_entries")


@pytest.mark.parametrize("mode", ["echo", "sticker", "irony", "rumor", "assessment"])
def test_jokes_and_unverified_personal_labels_have_no_confirmed_step(room, mode):
    r = room
    say(r, "p", "早起计划要一起报名吗", "林")
    text = {
        "irony": "确认五点集合才怪，反讽啦",
        "rumor": "据说小夏确认五点集合",
        "assessment": "大家确认小林的能力最差",
    }.get(mode, "确认五点集合")
    say(r, "b", text, "夏", reply_to="p")
    if mode in ("echo", "sticker"):
        for person in ["余", "邹"]:
            say(
                r,
                "reply-" + person,
                text if mode == "echo" else "[表情包]",
                person,
                reply_to="b",
                kind="text" if mode == "echo" else "sticker",
            )
    build(r)
    data = query(r, "早起计划")
    assert "conclusion" not in stages(data) and not table(r, "memory_entries")
    if mode != "rumor" and mode != "assessment":
        assert "banter" in stages(data)


def test_chronological_withdrawal_preserves_prior_source_and_invalidates_decision(room):
    r = room
    say(r, "idea", "读书会提议周六举办", "林")
    say(r, "confirm", "确认周六上午", "唐", reply_to="idea")
    say(r, "cancel", "取消，天气太差。", "唐", reply_to="confirm")
    build(r)
    data = query(r, "读书会")
    assert stages(data) == ["proposal", "conclusion", "retracted"]
    assert "天气太差" in data["items"][-1]["text"]


def test_forgetting_linked_evidence_invalidates_postings_vectors_and_unindexed_fallback(room):
    r = room
    r.app.history_encoder = Tiny()
    r.app.set_history_index(ROOM, mode="all")
    r.app.receive(ROOM, Message("source", ALICE, "喜欢喝红茶", r.now[0] - 300, author="知知"))
    say(r, "other", "周五喝绿茶", "林")
    build(r)
    assert vectors.advance(r.app.store, ROOM.key, r.app.history_encoder) == "batch"
    save(r, "consent", "记住我喜欢喝红茶")
    # Import a previously linked, ordinary attestation in addition to the explicit request.
    with r.app.store.write() as db:
        db.execute(
            "INSERT INTO memory_entry_sources SELECT s,id,revision,'source','support' FROM memory_entries"
        )
    assert query(r, "红茶")["items"]
    assert "忘掉" in save(r, "forget", "忘掉喝红茶", "forget")
    assert not query(r, "红茶")["items"]
    for name in ("topic_steps", "topic_fts", "text_vectors"):
        assert len(table(r, name)) == 1
    r.app = r.reopen(r.app.native_read)
    assert not query(r, "红茶")["items"] and query(r, "绿茶")["items"]
    assert not build(r)
    with r.app.store.read() as db:
        row = db.execute("SELECT body,excluded FROM events WHERE key='source'").fetchone()
        assert tuple(row) == ("喜欢喝红茶", 0)


def test_raw_sources_only_no_assistant_receipts_reports_or_requests(room):
    r = room
    r.app.receive(ROOM, Message("bot-echo", ROOM.account, "确认机器人结论", r.now[0]))
    for kind in ("system", "bot", "sticker"):
        say(r, kind, "群报确认月报", kind=kind)
    say(r, "cmd", "/帮助")
    say(r, "human", "待定")
    r.model.replies = ["确认机器人结论"]
    rid = receive(r, "帮我总结群报")
    assert r.app.work_one() == rid
    assert deliver(r).text
    build(r)
    assert [i["source_event_id"] for i in table(r, "topic_steps")] == ["human"]
    assert not query(r, "机器人结论")["items"]


def test_lexical_and_optional_vector_candidates_share_the_same_scope(room):
    r = room
    r.app.history_encoder = Tiny()
    r.app.set_history_index(ROOM, mode="all")
    say(r, "one", "采购清单要调整")
    say(r, "two", "采购同事的数据已经排除")
    say(r, "three", "预算明天调整")
    build(r)
    vectors.advance(r.app.store, ROOM.key, r.app.history_encoder)
    r.app.exclude(ROOM, "two")
    data = recall(r, Sources(snapshot(r), r.app.history_encoder), "预算购置")
    assert any(i["relation"] == "semantic_lead" and "采购清单" in i["text"] for i in data["items"])
    assert any(i["relation"] == "keyword_lead" and "预算" in i["text"] for i in data["items"])
    assert "同事" not in str(data)


def test_busy_low_space_budget_and_durable_watermark(room, monkeypatch):
    r = room
    for n in range(4):
        say(r, str(n), "青云观星计划提议" + str(n))
    with monkeypatch.context() as m:
        m.setattr(indexing, "MIN_FREE", 10**20)
        assert indexing.advance(r.app.store, ROOM.key) == "low_space"
    with r.app.store.write():
        assert indexing.advance(r.app.store, ROOM.key) == "busy"
    assert not table(r, "topic_fts") and not table(r, "topic_steps")
    monkeypatch.setattr(indexing, "CPU_SECONDS", 0)
    assert indexing.advance(r.app.store, ROOM.key) == "batch"
    assert [n["source_event_id"] for n in table(r, "topic_steps")] == ["0"]
    r.app = r.reopen(r.app.native_read)
    assert len(build(r)) == 3
    assert len(table(r, "topic_fts")) == 4 and not r.model.calls


def test_foreground_does_not_wait_for_archiver_or_spend_extra_model_calls(room, monkeypatch):
    r = room
    say(r, "source", "校庆提议周六")
    start, finish, reply = Event(), Event(), Event()
    prepare = indexing._prepare

    def hold(*args):
        start.set()
        assert finish.wait(5)
        return prepare(*args)

    def respond():
        reply.set()
        return "你好。"

    monkeypatch.setattr(indexing, "_prepare", hold)
    r.model.replies = [respond]
    with workers(r.app, None, chat_workers=1, connection_limit=1, interval=0.01):
        try:
            assert start.wait(2)
            assert receive(r, "打个招呼")
            assert reply.wait(2) and len(r.model.calls) == 1
            assert not table(r, "topic_steps")
        finally:
            finish.set()
        until = monotonic() + 2
        while not table(r, "topic_steps") and monotonic() < until:
            sleep(0.01)
    assert len(table(r, "topic_steps")) == 1 and len(r.model.calls) == 1


@pytest.mark.parametrize("invalidate", ["exclude", "disabled", "reset"])
def test_projection_race_cannot_reinsert_a_retired_message(room, monkeypatch, invalidate):
    r = room
    say(r, "old", "运动会通知")
    prepare = indexing._prepare

    def retire(*args):
        plan = prepare(*args)
        if invalidate == "exclude":
            r.app.exclude(ROOM, "old")
        if invalidate == "disabled":
            r.app.set_skill(ROOM, "archive", enabled=False)
        if invalidate == "reset":
            with r.app.store.write() as db:
                db.execute("INSERT INTO conversation_resets SELECT s,actor,seq FROM events WHERE key='old'")
        return plan

    monkeypatch.setattr(indexing, "_prepare", retire)
    assert indexing.advance(r.app.store, ROOM.key) == "batch"
    assert not table(r, "topic_steps") and not table(r, "topic_fts")


@pytest.mark.parametrize("late", [False, True])
def test_follow_model_across_a_busy_week_even_from_a_unique_old_detail(room, late):
    r = room
    r.now[0] = day(21, 9)
    say(r, "first", START, "林", at=day(15))
    build(r)
    for n in range(110):
        say(r, str(n), "普通聊天" + str(n), "路人", at=day(16 if n < 55 else 18) + n * 1000)
        if n == 55 and not late:
            say(r, "change", CHANGE, "岚", at=day(17))
    build(r, batch=24)
    say(r, "decision", FINAL, "唐", at=day(19))
    build(r)
    if late:
        say(r, "change", CHANGE, "岚", at=day(17))
        build(r)
    data = query(r, "预算")
    assert [i["text"] for i in data["items"]] == [START, CHANGE, FINAL]
    assert stages(data) == ["proposal", "change", "conclusion", "open_item"]


def test_old_database_update_only_reindexes_already_opted_in_nodes(room):
    r = room
    r.app.set_skill(ROOM, "archive", enabled=False)
    say(r, "omitted", "停用时的普通群聊")
    r.app.set_skill(ROOM, "archive", enabled=True)
    say(r, "input", "红叶观赏提议")
    build(r)
    with r.app.store.write() as db:
        db.execute("DROP TRIGGER expire_topic_postings")
        db.execute("DROP TABLE topic_fts")
        db.execute("DROP TABLE topic_steps")
    r.app = r.reopen(r.app.native_read)
    assert query(r, "红叶")["items"]
    assert build(r) == ["batch"]
    assert [n["source_event_id"] for n in table(r, "topic_steps")] == ["input"]
    assert len(table(r, "topic_fts")) == 1


def test_missing_fts5_falls_back_to_originals_without_authority_changes(room, monkeypatch):
    from wechat_agent.v3.persistence.readers import Snapshot

    r = room
    say(r, "src", "长风展览改期到周二")
    build(r)
    original = Snapshot.execute

    def unavailable(self, statement, parameters=()):
        if "topic_fts MATCH" in statement:
            raise sqlite3.OperationalError("no such module: fts5")
        return original(self, statement, parameters)

    monkeypatch.setattr(Snapshot, "execute", unavailable)
    assert query(r, "长风 改期")["items"][0]["speaker"] == "云"
    r.app.exclude(ROOM, "src")
    assert not query(r, "长风 改期")["items"]


def test_scope_and_redaction_of_postings(room):
    r = room
    say(r, "src", f"春季活动确认在周末，联系 {SYNTHETIC_MEMBER} 或 13800138000")
    build(r)
    with r.app.store.read() as db:
        for term in [SYNTHETIC_MEMBER, "13800138000", "春季活动"]:
            found = db.execute(
                "SELECT EXISTS(SELECT 1 FROM topic_fts WHERE topic_fts MATCH ? AND s=?)",
                (probes(ROOM.key, term), ROOM.key),
            ).fetchone()[0]
            assert bool(found) == (term == "春季活动")
    assert "synthetic" not in str(query(r, "春季活动"))


def test_isolated_workers_progress_even_if_the_optional_vector_encoder_blocks(room):
    r = room
    r.app.history_encoder = Tiny()
    r.app.set_history_index(ROOM, mode="new")
    held, release = Event(), Event()

    def stall():
        held.set()
        assert release.wait(5)

    r.app.history_encoder.during = stall
    say(r, "a", "图书馆采购计划")
    with workers(r.app, ROOM, interval=0.01):
        try:
            assert held.wait(2)
            say(r, "b", "图书馆采购计划确认下单")
            until = monotonic() + 4
            while len(table(r, "topic_steps")) < 2 and monotonic() < until:
                sleep(0.01)
            assert len(table(r, "topic_steps")) == 2
            assert not table(r, "text_vectors")
        finally:
            release.set()
    assert not r.model.calls


def test_archive_schedule_rotates_hot_scopes_under_one_host_budget(room, monkeypatch):
    r = room
    r.app.configure(OTHER, enabled=True)
    r.app.set_skill(OTHER, "grounded_memory", enabled=True)
    r.app.receive(OTHER, Message("other", "actor林", "新计划", r.now[0]))
    say(r, "home", "讨论采购")
    seen = []

    def batch(store, s):
        seen.append(s)
        return "batch"

    class Clock:
        ticks = 0

        def wait(self, delay):
            assert delay == 0.25
            self.ticks += 1
            assert self.ticks == len(seen)

        def is_set(self):
            return self.ticks == 4

    monkeypatch.setattr(indexing, "advance", batch)
    vectors.worker(r.app, None, Clock(), archive=True)
    assert seen == sorted([ROOM.key, OTHER.key]) * 2


@pytest.mark.parametrize("word", ["尚未确认", "不确认", "请确认", "不能确定", "还需要确认", "未能决定"])
def test_unresolved_sibling_never_becomes_an_affirmative_clause(room, word):
    say(room, "decision", f"显卡确认 A17，D40 {word}")
    build(room)
    data = query(room, "显卡")
    assert stages(data) == ["conclusion", "open_item"]
    assert "D40" not in data["topics"][0]["steps"][0]["text"]
    assert "只有提议" not in data["use"]


def test_publisher_reset_hides_pre_reset_aliases_even_for_later_messages(room):
    r = room
    r.app.receive(
        ROOM,
        Message(
            "alias", "actor云", "观星计划买票", r.now[0], author="小云", group_card="小云", nickname="Cloudy"
        ),
    )
    build(r)
    assert query(r, "观星", speaker="Cloudy")["items"]
    with r.app.store.write() as db:
        db.execute("INSERT INTO conversation_resets SELECT s,actor,seq FROM events WHERE key='alias'")
    say(r, "new", "观星计划改期")
    build(r)
    assert not query(r, "观星", speaker="Cloudy")["items"]
    assert "小云" not in str(query(r, "观星"))


def test_legacy_author_reset_blocks_upgrade_backfill(room):
    r = room
    say(r, "old", "观星计划确认买票")
    build(r)
    with r.app.store.write() as db:
        db.execute("DROP TRIGGER expire_topic_on_reset")
        db.execute("DROP TRIGGER expire_topic_postings")
        db.execute("DROP TABLE topic_fts")
        db.execute("INSERT INTO conversation_resets SELECT s,actor,seq FROM events WHERE key='old'")
    r.app = r.reopen(r.app.native_read)
    assert build(r) == []
    assert not table(r, "topic_fts") and not table(r, "topic_steps")
    assert not query(r, "观星")["items"]


def test_more_than_a_page_of_idle_chat_does_not_mask_pending_change(room):
    r = room
    say(r, "start", START, "安")
    build(r)
    say(r, "change", CHANGE, "程")
    for n in range(60):
        say(r, f"filler{n}", "普通闲聊", "路人")
    say(r, "final", FINAL, "夏")
    data = query(r, "预算")
    assert [item["text"] for item in data["items"]] == [START, CHANGE, FINAL]
    assert stages(data) == ["proposal", "change", "conclusion", "open_item"]
    assert data["topics"][0]["raw_fallback"]


@pytest.mark.parametrize("author", ["夏", "别人"])
def test_unquoted_denial_requires_matching_topic_and_author(room, author):
    r = room
    say(r, "confirmed", "西山露营确认周六出发", "夏")
    say(r, "denial", "西山露营我没有同意周六出发", author, delta=900000)
    say(r, "unrelated", "东海看日出我没有同意", "夏")
    build(r)
    data = query(r, "西山露营")
    assert ("conclusion" in stages(data)) == (author != "夏")
    assert "东海" not in str(data)
