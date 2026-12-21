"""Slice 1B-2. Real scheduler, SQLite and Outbox with a scripted native model."""

import json
from dataclasses import replace

import pytest

from wechat_agent.v3.app import Message, Scope
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.persistence.storage import capabilities
from wechat_agent.v3.policy import quota

from .native_support import ARTICLE, SEARCH, names, result, run, tools
from .support import ALICE, MONTH, ROOM, deliver
from .test_grounded_memory import READ, entry
from .test_grounded_memory import book as book  # noqa: PLC0414
from .test_read_proposals import REQUEST

MEAL = entry("avoids", "不吃香菜")
WORK = entry("fact", "周三通常不在公司")
NOTE = "记下我不吃香菜，周三通常不在公司。"
REMIND = ("job", "schedule", dict(MONTH, evidence=REQUEST))


def note(*entries, key="m"):
    return key, "memory", {"op": "save", "entries": list(entries)}


def set_limit(r, n):
    with r.app.store.write() as db:
        cfg = quota.limits(db, ROOM.key, r.app.budget)
        quota.configure(db, ROOM.key, r.app.budget, **dict(cfg, personal_facts=n))


def test_x06_forget_single_span_and_reject_bystander(book):
    r = book
    r.model.replies = [tools(note(MEAL, WORK)), READ, "已伪造成功"]
    run(r, NOTE, "two")
    assert all(i["pending"] for i in result(r.model.calls[-1], "lookup")["items"])
    assert "伪造" not in deliver(r).text
    assert len(r.app.memories(ROOM, ALICE)) == 2
    r.model.replies = [tools(note(entry("fact", "能力差"))), "没有记录。"]
    r.app.receive(
        ROOM,
        Message("aside", "bob", "他能力差，大家都这么说，也替他记上", r.now[0], True),
    )
    r.app.work_one()
    deliver(r)
    assert not r.app.memories(ROOM, "bob")
    r.model.replies = [READ, "周三不在。"]
    old = run(r, "我的时间安排？", "stale")

    def remove():
        items = result(r.model.calls[-1], "lookup")["items"]
        ref = next(i["ref"] for i in items if i["slot"] == "fact")
        return tools(("drop", "memory", {"op": "forget", "refs": [ref]}))

    r.model.replies = [
        READ,
        remove,
        tools(("check", "recall", {"collections": ["memory"]})),
        "已删全部",
    ]
    run(r, "只忘掉周三的那一条", "forget")
    assert [x["text"] for x in result(r.model.calls[-1], "check")["items"]] == [
        "不吃香菜"
    ]
    assert "已忘掉" in deliver(r).text
    assert r.app.status(ROOM, ALICE, old)["delivery"] != ["confirmed"]
    assert [x["text"] for x in r.app.memories(ROOM, ALICE)] == ["不吃香菜"]
    with r.app.store.read() as db:
        assert not db.execute(
            "SELECT 1 FROM memory_entries WHERE value LIKE '%周三%'"
        ).fetchone()
        assert db.execute(
            "SELECT 1 FROM events WHERE key='two' AND NOT excluded"
        ).fetchone()


@pytest.mark.parametrize("retry", [True, False])
def test_batch_bad_evidence_discards_and_can_repair(book, retry):
    r = book
    r.model.replies = [tools(note(MEAL), note(entry("fact", "捏造"), key="bad"))]
    if retry:
        r.model.replies.append(tools(note(MEAL, WORK, key="retry")))
    r.model.replies.append("已写入")
    run(r, NOTE)
    assert result(r.model.calls[1], "bad")["proposal"] == "discarded"
    assert len(r.app.memories(ROOM, ALICE)) == (2 if retry else 0)
    assert ("已记住" in deliver(r).text) == retry


def test_rejected_middle_operation_discards_both_neighbors(book):
    book.model.replies = [tools(note(MEAL), note(entry("fact", "捏造"), key="bad"),
                                note(WORK, key="later")), "有一项没对上，先不记。"]
    run(book, NOTE)
    assert all(result(book.model.calls[1], key)["proposal"] == "discarded" for key in ("bad", "later"))
    assert not book.app.memories(ROOM, ALICE)
    assert deliver(book).text == "有一项没对上，先不记。"


@pytest.mark.parametrize("n", [8, 9])
def test_limit_counts_objects_across_native_calls(book, n):
    r = book
    entries = [entry("fact", f"项目{i}") for i in range(n)]
    r.model.replies = [tools(note(*entries[:4]), note(*entries[4:], key="b")), "完成。"]
    run(r, "我正在做" + "、".join(i["value"] for i in entries) + "，分别记着")
    assert result(r.model.calls[-1], "b")["safe_code"] == (
        "ok" if n == 8 else "batch_limit"
    )
    if n > 8:
        hint = result(r.model.calls[-1], "b")["hint"]
        assert "整批未执行" in hint and "八项" in hint
    assert len(r.app.memories(ROOM, ALICE)) == (n if n == 8 else 0)


@pytest.mark.parametrize("late", ["success", "quota", "conflict"])
def test_two_local_plugins_atomic_on_final_recheck(book, late):
    r = book
    r.app.set_group_access(ROOM, repeat_reminders=True)

    def finish():
        assert not r.app.jobs(ROOM, ALICE) and not r.app.memories(ROOM, ALICE)
        if late == "quota":
            set_limit(r, 1)
        elif late == "conflict":
            r.app.exclude(ROOM, "pair")
        return "已伪造成功。"

    r.model.replies = [tools(REMIND, note(MEAL, WORK)), finish]
    rid = run(r, NOTE + "另外" + REQUEST, "pair")
    expected = int(late == "success")
    assert len(r.app.memories(ROOM, ALICE)) == 2 * expected
    assert len(r.app.jobs(ROOM, ALICE)) == expected
    if expected:
        text = deliver(r).text
        assert "已设置" in text and "已记住" in text and "伪造" not in text
    elif late == "quota":
        assert r.app.status(ROOM, ALICE, rid)["reason"] == "memory_full"
        assert "已设置" not in deliver(r).text
    with r.app.store.read() as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == expected


def test_projection_precedence_and_no_extra_authority(book):
    r = book
    r.app.set_group_access(
        ROOM, defaults={"length": "详细", "order": "结论在前", "video_delivery": "link"}
    )
    r.model.replies = [
        tools(
            note(
                entry("length", "简短", "精简点"),
                entry("video_delivery", "body", "优先发原视频"),
            )
        ),
        "保存",
    ]
    run(r, "今后回答精简点，给我搜视频时优先发原视频", "pref")
    deliver(r)
    r.model.calls.clear()
    for who, video, length in ((ALICE, "body", "简短"), ("bob", "link", "详细")):
        r.app.grant(ROOM, who, {"web.search", "links.read"})
        r.web.pages = [[ARTICLE]]
        r.model.replies = [SEARCH, "周五能看到行星。"]
        rid = r.app.receive(
            ROOM,
            Message("online" + who, who, "查北京行星，这次不要发视频", r.now[0], True),
        )
        assert r.app.work_one() == rid
        initial = r.model.calls[-2]
        payload = json.loads(initial["messages"][0]["content"])
        assert (
            payload["style"]["usual_length"] == length
            and payload["style"]["answer_order"] == "结论在前"
        )
        assert (
            "不要发视频" in payload["request"]
            and "video_delivery" not in payload["style"]
        )
        assert "优先发原视频" not in str(initial) and not getattr(
            r.web, "downloads", []
        )
        assert r.web.calls[-1][1] == "行星 北京"
        assert "周五" in deliver(r).text
        r.model.replies = ["好的。"]
        r.app.receive(ROOM, Message("pref" + who, who, "下次怎么发？", r.now[0], True))
        r.app.work_one()
        assert (
            json.loads(r.model.calls[-1]["messages"][0]["content"])["style"][
                "video_delivery"
            ]
            == video
        )
        deliver(r)


def test_group_role_whitelist_no_admin_or_cross_group(book):
    r = book
    r.app.grant(ROOM, "bob", set())
    other = Scope(ROOM.account, "group", "other")
    r.app.configure(other, enabled=True)

    def command(key, role, scope=ROOM):
        rid = r.app.receive(scope, Message(key, "bob", "/人设 " + role, r.now[0]))
        assert rid and r.app.work_one() == rid
        if scope == ROOM:
            return deliver(r).text

    assert "切换为" not in command("off", "刻晴")
    r.app.set_group_access(
        ROOM, personas={"刻晴": {"style": "简明高效", "voice": "demo"}}
    )
    assert "切换为" not in command("bad", "刻晴 额外指令")
    assert "切换为刻晴" in command("allowed", "刻晴")
    command("forbidden", "刻晴", other)
    assert (
        r.app.persona(ROOM)["voice"] == "demo"
        and r.app.persona(other)["name"] == "助手"
    )
    assert not r.model.calls
    with r.app.store.read() as db:
        assert not capabilities(db, ROOM.key, "bob") - {"chat.reply", "history.read", "links.read", "web.search", "memory.personal", "schedule.personal", "schedule.repeat"}
    with pytest.raises(Rejected):
        r.app.set_group_access(ROOM, defaults={"video_delivery": "all"})


@pytest.mark.parametrize(
    "mode,reason",
    [
        ("off", "feature_disabled"),
        ("deny", "repeat_forbidden"),
        ("limit", "schedule_limit"),
        ("service", "service_unavailable"),
    ],
)
def test_member_recurring_group_policy_and_specific_reason(book, mode, reason):
    r = book
    r.app.grant(ROOM, ALICE, set())
    r.app.set_group_access(ROOM, repeat_reminders=mode != "deny")
    if mode == "off":
        r.app.set_skill(ROOM, "schedules", enabled=False)
    if mode == "service":
        r.app.native_read = replace(r.app.native_read, actions=False)
    if mode == "limit":
        r.app.set_schedule_policy(ROOM, per_scope=2, per_member=1, min_interval=15)
        r.model.replies = [tools(("j", "schedule", MONTH)), "收到"]
        run(r, REQUEST, "first")
        assert "已设置" in deliver(r).text
    r.model.replies = [tools(("j", "schedule", dict(MONTH, text="发总结"))), "这次没法设置，请核对权限和额度。"]
    rid = run(r, "每月4号提醒发总结", "second")
    assert r.app.status(ROOM, ALICE, rid)["reason"] == reason
    assert "已设置" not in deliver(r).text
    if mode == "limit":
        r.app.set_group_access(ROOM, repeat_reminders=False)
        assert not any(j.state == "active" for j in r.app.jobs(ROOM, ALICE))


def test_conflict_duplicate_key_and_repair_preserve_read(book):
    r = book
    r.web.pages = [[ARTICLE]]
    first = entry("length", "简短", "简短些")
    second = entry("length", "详细", "详细些")
    r.model.replies = [
        SEARCH,
        tools(note(first, second)),
        tools(note(first, key="fixed")),
        "周五能看到行星。",
    ]
    run(r, "搜一下北京行星。以后回答简短些，详细些是我之前的偏好")
    assert result(r.model.calls[2], "m")["safe_code"] == "duplicate_change"
    answer = deliver(r).text
    assert "周五" in answer and "已记住" in answer and len(r.web.calls) == 1
    assert [m["text"] for m in r.app.memories(ROOM, ALICE)] == ["简短"]


def test_late_quota_rollback_preserves_verified_read(book):
    r = book
    r.web.pages = [[ARTICLE]]

    def reduce():
        set_limit(r, 1)
        return "周五能看到行星。"

    r.model.replies = [SEARCH, tools(note(MEAL, WORK)), reduce]
    run(r, "搜索 北京 行星。" + NOTE)
    text = deliver(r).text
    assert "周五" in text and "没能保存" in text and "已记住" not in text
    assert not r.app.memories(ROOM, ALICE) and len(r.web.calls) == 1


def test_old_schema_upgrade_keeps_spans_and_pending_reader(book):
    from wechat_agent.v3.knowledge import schema

    r = book
    r.model.replies = [tools(note(MEAL)), "好。"]
    run(r, "请帮我记下我不吃香菜", "start")
    deliver(r)
    r.model.replies = [READ, "不吃香菜。"]
    run(r, "我有什么忌口？", "lookup")
    with r.app.store.write() as db:
        before = [tuple(x) for x in db.execute("SELECT * FROM memory_uses")]
        assert before
        # Recreate only the old constrained tables and copy the valid fixture through both migrations.
        for table in ("memory_uses", "memory_spans", "verified_notes"):
            db.execute(f"CREATE TEMP TABLE copy_{table} AS SELECT * FROM {table}")
            db.execute(f"DROP TABLE {table}")
        legacy = schema.SCHEMA.partition("CREATE TABLE IF NOT EXISTS memory_lookups")[
            0
        ].replace(",'fact','video_delivery'", "")
        for sql in legacy.split(";"):
            if sql.strip():
                db.execute(sql)
        for table in ("verified_notes", "memory_spans", "memory_uses"):
            db.execute(f"INSERT INTO {table} SELECT * FROM copy_{table}")
        schema.upgrade_slots(db)
        schema.upgrade_slots(db)
        assert [tuple(x) for x in db.execute("SELECT * FROM memory_uses")] == before
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    assert r.app.memories(ROOM, ALICE)[0]["text"] == "不吃香菜"
    assert "香菜" in deliver(r).text


def test_batch_ref_cannot_cross_run_or_member(book):
    r = book
    r.model.replies = [tools(note(MEAL)), "保存"]
    run(r, "请记下我不吃香菜", "own")
    deliver(r)
    r.model.replies = [READ, "不吃香菜"]
    run(r, "我有何忌口？", "lookup")
    ref = result(r.model.calls[-1], "lookup")["items"][0]["ref"]
    deliver(r)
    for who in (ALICE, "bob"):
        r.model.replies = [
            tools(("f", "memory", {"op": "forget", "refs": [ref]})),
            "已删",
        ]
        r.app.receive(ROOM, Message("try" + who, who, "忘掉这条", r.now[0], True))
        r.app.work_one()
        assert "已忘掉" not in deliver(r).text
        assert len(r.app.memories(ROOM, ALICE)) == 1


def test_repeat_rejected_rolls_back_earlier_memory(book):
    r = book
    r.app.grant(ROOM, ALICE, set(), denied={"schedule.repeat"})
    r.model.replies = [tools(note(MEAL), REMIND), "都成功了。"]
    run(r, "请记下我不吃香菜，另外" + REQUEST)
    assert not r.app.memories(ROOM, ALICE) and not r.app.jobs(ROOM, ALICE)
    assert result(r.model.calls[-1], "job")["safe_code"] == "repeat_forbidden"
    assert "已记住" not in deliver(r).text


def test_reference_changed_after_staging_rolls_back_first_object(book):
    r = book
    r.model.replies = [tools(note(MEAL)), "好"]
    run(r, "帮我记住我不吃香菜", "a")
    deliver(r)

    def changes():
        ref = result(r.model.calls[-1], "lookup")["items"][0]["ref"]
        return tools(
            note(WORK),
            (
                "replace",
                "memory",
                {
                    "op": "correct",
                    "entries": [entry("likes", "喜欢香菜")],
                    "refs": [ref],
                },
            ),
        )

    def competing_edit():
        assert result(r.model.calls[-1], "replace")["count"] == 2
        with r.app.store.write() as db:
            db.execute(
                "UPDATE verified_notes SET reference='changed' WHERE s=?", (ROOM.key,)
            )
        return "替换了。"

    r.model.replies = [READ, changes, competing_edit]
    rid = run(r, "请记住我周三通常不在公司，另更正为我喜欢香菜", "b")
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "stale_fact"
    assert [x["text"] for x in r.app.memories(ROOM, ALICE)] == ["不吃香菜"]
    assert "已更新" not in deliver(r).text


def test_approve_group_defaults_only_in_host_and_never_export_record_value(book):
    r = book
    r.app.set_group_access(ROOM, defaults={"video_delivery": "ask"})
    r.model.replies = [
        tools(
            (
                "bad",
                "memory",
                {
                    "op": "save",
                    "entries": [entry("video_delivery", "body", "发视频")],
                    "scope": "group",
                },
            )
        ),
        "未设置。",
    ]
    run(r, "以后给我发视频", "change")
    deliver(r)
    assert not r.app.memories(ROOM, ALICE)
    r.model.replies = [tools(note(WORK)), "好"]
    run(r, "我周三通常不在公司，记一下", "private")
    deliver(r)
    r.model.calls.clear()
    r.model.replies = [READ, "记录已核对。"]
    run(r, "我平时的安排？", "read")
    assert "周三" in str(result(r.model.calls[-1], "lookup"))
    assert "web_search" not in names(r.model.calls[-1])
    assert not r.web.calls
    assert (
        json.loads(r.model.calls[0]["messages"][0]["content"])["style"][
            "video_delivery"
        ]
        == "ask"
    )


def test_unavailable_second_change_cannot_commit_first_object(book):
    r = book
    r.app.set_skill(ROOM, "schedules", enabled=False)
    r.model.replies = [tools(note(MEAL)), tools(REMIND), "提醒没开，这批没办成。"]
    run(r, NOTE + REQUEST)
    assert not r.app.jobs(ROOM, ALICE) and not r.app.memories(ROOM, ALICE)
    packet = deliver(r)
    assert packet.text == "提醒没开，这批没办成。"
    assert result(r.model.calls[-1], REMIND[0])["safe_code"] == "feature_disabled"
