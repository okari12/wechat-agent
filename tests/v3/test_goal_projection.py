"""Committed goals are private, current-revision facts. Delivery remains live evidence."""

from dataclasses import replace

import pytest

from wechat_agent.v3 import diagnostics
from wechat_agent.v3.activity import projection, view
from wechat_agent.v3.contracts import encode

from .native_support import run
from .support import ALICE, ROOM, deliver
from .test_activity import prompt, schedule
from .test_diagnostics import question


@pytest.fixture
def native(trial):
    trial.app.native_read = replace(trial.app.native_read, actions=True)
    trial.app.grant(ROOM, ALICE, {"history.read", "schedule.repeat"})
    return trial


def insert(db, rid, n, kind, result="completed", code="ok", parts=(), revision=1):
    db.execute(
        "INSERT INTO goal_results VALUES(?,?,?,?,?,?,?,?)",
        (ROOM.key, rid, revision, n, kind, result, code, encode(parts)),
    )


def inspect(r, rid):
    with r.app.store.read() as db:
        row = db.execute("SELECT * FROM runs WHERE s=? AND id=?", (ROOM.key, rid)).fetchone()
        return projection.describe(db, row, diagnostics.summary(db, row))


@pytest.mark.parametrize("multiple", [False, True])
def test_bare_question_does_not_undo_schedule_when_packet_fails(native, multiple):
    r = native
    rid = schedule(r)
    if multiple:
        with r.app.store.write() as db:
            insert(db, rid, 1, "reading", "failed", "empty_result")
            insert(db, rid, 2, "schedule", parts=[{"part": 0}])
    packet = r.app.delivery.claim(ROOM, "desk")
    r.app.delivery.receipt(ROOM, "desk", packet.attempt, "failed")
    assert question(r) == r.app.work_one()
    text = deliver(r).text
    assert "已创建提醒" in text and "确认消息发送失败" in text
    assert ("查阅未完成" in text) == multiple
    assert len(r.app.jobs(ROOM, ALICE)) == 1 and len(r.model.calls) == 2


def test_recent_private_goals_filter_revision_recheck_receipt_and_hide_on_public_quote(native):
    r = native
    r.app.grant(ROOM, "bob", {"history.read"})
    rid = schedule(r)
    with r.app.store.write() as db:
        insert(db, rid, 1, "reading", "partial", "private.invalid.url", [{"part": 0}])
        insert(db, rid, 2, "schedule", parts=[{"part": 0}])
        insert(db, rid, 3, "computation", revision=2)
    packet = deliver(r, "uncertain")
    data = inspect(r, rid)
    assert data["execution"] == "部分完成"
    assert len(data["goals"]) == 2 and "送达未知" in projection.explain(data)
    assert not any(x in encode(data) for x in ("private.invalid", "发月报", "computation", rid))
    r.app.delivery.receipt(ROOM, "desk", packet.attempt, "confirmed")
    assert all(g["receipt"] == "微信已确认" for g in inspect(r, rid)["goals"])
    assert question(r, "public", actor="bob", reply_to=packet.item) == r.app.work_one()
    assert deliver(r).text == "这条回复有微信确认回执。"
    assert question(r, "own") == r.app.work_one()
    assert "查阅部分完成" in deliver(r).text


def test_bundle_evidence_is_never_an_individual_receipt(native):
    r = native
    rid = schedule(r)
    with r.app.store.write() as db:
        item = db.execute("SELECT id FROM outbox WHERE run=?", (rid,)).fetchone()[0]
        db.execute("UPDATE outbox SET kind='forward_bundle',state='confirmed' WHERE id=?", (item,))
        db.execute(
            "INSERT INTO artifacts VALUES(?,?,?,1,'media',1,'secret','secret','sha','image/png',1,?)",
            (ROOM.key, "a", rid, r.now[0] + 5000),
        )
        db.execute("INSERT INTO presentations VALUES(?,?,1,'a','sha')", (ROOM.key, item))
        for n in (1, 2):
            insert(db, rid, n, "attachment", parts=[{"part": 0, "position": n}])
        insert(db, rid, 3, "reading", parts=[{"part": 99}])
    linked, missing, unknown = inspect(r, rid)["goals"]
    assert linked["receipt"] == "合并包微信已确认，原件无独立回执"
    assert missing["receipt"] == "合并包微信已确认，无单项凭据"
    assert unknown["receipt"] == "送达未知"
    with r.app.store.write() as db:
        db.execute("UPDATE outbox SET kind='text' WHERE id=?", (item,))
    assert "原件未发送" in projection.explain(inspect(r, rid))


def test_partial_answer_clarification_and_bounded_context(native):
    r = native
    r.model.replies = ["请补充时间。"]
    rid = run(r, "你好", "start")
    with r.app.store.write() as db:
        insert(db, rid, 1, "schedule", "needs_input", "reminder_missing_time")
        for n in range(2, 14):
            insert(db, rid, n, "reading", parts=[{"part": 0}])
    deliver(r)
    assert "提醒未创建" in projection.explain(inspect(r, rid))
    r.model.replies = ["好的"]
    run(r, "说说之前那次的情况", "next")
    data = prompt(r)
    assert len(encode(data["last_activity"]).encode()) <= view.MAX_BYTES
    assert data["last_activity"]["more_goals"] and data["last_activity"]["goals"][0]["kind"] == "schedule"
    assert len(encode(data["last_issue"]).encode()) <= diagnostics.MAX_CONTEXT_BYTES


def test_failed_delivery_does_not_downgrade_completed_work(native):
    r = native
    rid = schedule(r)
    with r.app.store.write() as db:
        insert(db, rid, 1, "schedule", parts=[{"part": 0}])
        insert(db, rid, 2, "reading", parts=[{"part": 0}])
    deliver(r, "uncertain")
    assert inspect(r, rid)["execution"] == "已完成"
    with r.app.store.write() as db:
        db.execute("UPDATE members SET revision=revision+1 WHERE s=? AND actor=?", (ROOM.key, ALICE))
    assert "goals" not in inspect(r, rid)


def test_history_lists_only_six_authorized_results(native):
    from .native_support import tools

    r = native
    for n in range(7):
        r.model.replies = ["收到"]
        rid = run(r, "你好", f"order{n}")
        with r.app.store.write() as db:
            insert(db, rid, 1, "reading" if n else "attachment", parts=[{"part": 0}])
            insert(db, rid, 2, "computation", "partial")
        deliver(r)
    r.model.replies = [tools(("recent", "recall", {"collections": ["activity"]})), "不可信结论"]
    run(r, "查一下我的执行记录", "history")
    history = deliver(r).text
    assert history.count("查阅已完成") == history.count("计算部分完成") == 6
    assert "附件" not in history


def test_status_for_two_goals_shows_held_schedule_without_replaying(native):
    r = native
    r.model.replies = ["查询已完成。"]
    rid = run(r, "你好", "request")
    with r.app.store.write() as db:
        insert(db, rid, 1, "reading", parts=[{"part": 0}])
        insert(db, rid, 2, "schedule", "failed", "repeat_forbidden")
    deliver(r)
    run(r, "刚才的查询和提醒都完成了吗？", "status")
    text = deliver(r).text
    assert "查阅已完成" in text and "提醒未创建" in text and "循环提醒的权限" in text
    assert len(r.model.calls) == 1 and not r.app.jobs(ROOM, ALICE)
