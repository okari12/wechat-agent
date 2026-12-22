"""Native commits and device callbacks with isolated synthetic providers and SQLite stores."""

import json

import pytest

from wechat_agent.v3.activity import diagnostics, projection
from wechat_agent.v3.contracts import Scope, encode

from .native_support import ARTICLE, SEARCH, run
from .support import ALICE, ROOM, deliver
from .test_compound_tasks import END, PRIMARY, SCHEDULE, SECOND
from .test_compound_tasks import combined as combined  # noqa: PLC0414
from .test_diagnostics import followup, question, status_view
from .test_grounded_memory import save
from .test_read_assets import MEDIA, approved, confirm, load
from .test_read_assets import gallery as gallery  # noqa: PLC0414


def execute(r):
    r.web.pages = [[ARTICLE]]
    r.model.replies = [SEARCH, SCHEDULE, END]
    rid = run(r, PRIMARY + SECOND)
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "create"
    return rid


def private(r, rid):
    with r.app.store.read() as db:
        row = db.execute("SELECT * FROM runs WHERE s=? AND id=?", (ROOM.key, rid)).fetchone()
        return diagnostics.summary(db, row)


def test_read_and_write_share_failed_packet_without_replay(combined):
    r = combined
    rid = execute(r)
    packet = r.app.delivery.claim(ROOM, "desk")
    assert r.app.delivery.receipt(ROOM, "desk", packet.attempt, "failed") == "failed"
    info = private(r, rid)
    assert {g["kind"] for g in info["goals"]} == {"reading", "schedule"}
    assert all(g["result"] == "completed" and g["receipt"] == "发送失败" for g in info["goals"])
    text=projection.explain(followup(r)["last_activity"])
    assert "查阅已完成" in text and "已创建提醒，确认消息发送失败" in text
    assert len(r.model.calls) == 4 and len(r.web.calls) == len(r.app.jobs(ROOM, ALICE)) == 1
    assert not any(
        secret in text + encode(info) for secret in ("行星", "北京 ", "发月报", "private=", ALICE, rid)
    )


def test_confirmed_group_item_reveals_only_its_receipt(combined):
    r = combined
    other = Scope("account", "group", "other")
    r.app.configure(other, enabled=True)
    r.app.grant(other, ALICE, {"history.read"})
    r.app.grant(ROOM, "bob", {"history.read"})
    packet_run = execute(r)
    packet = deliver(r)
    assert question(r, "other-room", scope=other, reply_to=packet.item) is None
    assert question(r, "other-person", actor="bob", reply_to="request") is None
    assert followup(r,"public",actor="bob",reply_to=packet.item)["last_activity"]=={"delivery":{"state":"confirmed"}}
    assert followup(r,"own",reply_to=packet.item)["last_activity"]["goals"]==private(r,packet_run)["goals"]
    assert len(r.model.calls)==5


def test_real_bundle_with_two_positions_has_one_receipt(combined):
    r = combined
    load(r, 2)
    r.model.replies.extend([approved(r, (1, 0), layout="bundle"), SCHEDULE, "行星周五可见。"])
    rid = run(r, MEDIA + SECOND)
    deliver(r)
    packet, status = confirm(r)
    assert status == "confirmed" and packet.kind == "forward_bundle" and len(packet.parts) == 2
    with r.app.store.read() as db:
        raw = db.execute(
            "SELECT parts FROM goal_results WHERE run=? AND kind='attachment'", (rid,)
        ).fetchone()
        assert json.loads(raw[0]) == [{"part": 1, "position": 1}, {"part": 1, "position": 2}]
    text=projection.explain(status_view(r,"刚才的附件和提醒都完成了吗？","query"))
    assert text.count("合并包微信已确认") == 1 and "原件无独立回执" in text and "已创建提醒" in text
    assert all(value not in text for value in ("private=", "发月报", rid, packet.item, "行星"))


@pytest.mark.parametrize("mode", ["excluded", "revoked", "forgotten"])
def test_goal_reference_is_not_a_permanent_grant(combined, mode):
    r = combined
    if mode == "forgotten":
        r.app.set_skill(ROOM, "grounded_memory", enabled=True)
        save(r, "name", "以后叫我青竹")
    rid = execute(r)
    packet = deliver(r)
    assert private(r, rid)["goals"]
    if mode == "excluded":
        r.app.exclude(ROOM, "request")
    elif mode == "revoked":
        r.app.grant(ROOM, ALICE, set())
    else:
        save(r, "forget", "忘掉青竹", "forget")
    assert not private(r, rid).get("goals")
    assert question(r, "again", reply_to=packet.item) is None


@pytest.mark.parametrize("actor", [ALICE, "bob"])
def test_requester_reset_blocks_even_a_public_quote(combined, actor):
    r = combined
    r.app.grant(ROOM, "bob", {"history.read"})
    execute(r)
    packet = deliver(r)
    with r.app.store.write() as db:
        through = db.execute("SELECT max(seq) FROM events WHERE s=?", (ROOM.key,)).fetchone()[0]
        db.execute("INSERT INTO conversation_resets VALUES(?,?,?)", (ROOM.key, actor, through))
    assert question(r, "reset", actor=actor, reply_to=packet.item) is None


def test_no_schedule_call_cannot_create_a_reminder_or_an_execution_receipt(combined):
    r = combined
    r.web.pages = [[ARTICLE]]
    r.model.replies = [SEARCH, "只查了资料，提醒还没设。"]
    rid = run(r, PRIMARY + SECOND)
    assert deliver(r).text == "只查了资料，提醒还没设。"
    assert not r.app.jobs(ROOM, ALICE)
    assert "schedule" not in str(private(r, rid).get("steps", []))


def test_denied_schedule_does_not_hide_completed_search(combined):
    r = combined
    r.web.pages = [[ARTICLE]]
    r.model.replies = [SEARCH, SCHEDULE, END]
    r.app.grant(ROOM, ALICE, {"links.read", "web.search"}, denied={"schedule.repeat"})
    rid = run(r, PRIMARY + SECOND)
    deliver(r)
    assert private(r, rid)["status"] == "partial"
    text=projection.explain(followup(r)["last_activity"])
    assert "查阅已完成" in text and "提醒未创建" in text and not r.app.jobs(ROOM, ALICE)


def test_public_reset_after_the_diagnostic_was_queued(combined):
    r = combined
    r.app.grant(ROOM, "bob", {"history.read"})
    execute(r)
    packet = deliver(r)
    with r.app.store.read() as db:
        through = db.execute("SELECT max(seq) FROM events WHERE s=?", (ROOM.key,)).fetchone()[0]
    diagnostic = question(r, "quoted", actor="bob", reply_to=packet.item)
    assert diagnostic
    with r.app.store.write() as db:
        db.execute("INSERT INTO conversation_resets VALUES(?,?,?)", (ROOM.key, "bob", through))
    r.model.replies = ["我查不到了。"]
    assert r.app.work_one() == diagnostic
    assert "last_activity" not in str(r.model.calls[-1]["messages"])
    assert deliver(r).text=="我查不到了。"


def test_real_bundle_text_fallback_cannot_confirm_originals(combined):
    r = combined
    load(r, 2)
    r.model.replies.extend([approved(r, (0, 1), layout="bundle"), SCHEDULE, "行星周五可见。"])
    rid = run(r, MEDIA + SECOND)
    deliver(r)
    bundle = r.app.delivery.claim(ROOM, "desk")
    assert bundle.kind == "forward_bundle"
    fallback = r.app.delivery.downgrade(ROOM, "desk", bundle.attempt, str, reason="proof_unsupported")
    assert fallback.kind == "text" and r.app.delivery.begin(ROOM, "desk", fallback.attempt)
    r.app.delivery.receipt(ROOM, "desk", fallback.attempt, "confirmed")
    goals = private(r, rid)["goals"]
    assert next(g for g in goals if g["kind"] == "attachment")["receipt"] == "原件未发送，微信已确认替代文字"
    text=projection.explain(status_view(r,"刚才的附件发出去了吗？","after"))
    assert "原件未发送" in text and "已创建提醒" in text and "合并包微信已确认" not in text


def test_repeat_permission_denied_does_not_hide_completed_search(combined):
    r = combined
    r.app.grant(ROOM, ALICE, {"history.read", "links.read", "web.search"}, denied={"schedule.repeat"})
    r.web.pages = [[ARTICLE]]
    r.model.replies = [SEARCH, SCHEDULE, END]
    rid = run(r, PRIMARY + SECOND)
    deliver(r)
    assert private(r, rid)["status"] == "partial"
    text=projection.explain(followup(r)["last_activity"])
    assert "查阅已完成" in text and "提醒未创建" in text and "权限" in text
    assert not r.app.jobs(ROOM, ALICE)
