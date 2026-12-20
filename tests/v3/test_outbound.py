"""Offline contracts from native tool selection through the real Outbox and fake device."""

import json
import sqlite3

import pytest

from wechat_agent.v3 import delivery
from wechat_agent.v3.contracts import Message, Rejected
from wechat_agent.v3.storage import Store

from .native_support import names, result, run, tools
from .support import ALICE, ROOM, deliver
from .test_read_assets import MEDIA, confirm, load
from .test_read_assets import gallery as gallery  # noqa: PLC0414


def history(r, n=1):
    for i in range(n):
        r.app.receive(ROOM, Message(f"secret-event-{i}", f"wxid_contact_{i}", "大家好",
                                    r.now[0] - 100 + i, author=f"同学{i}"))


def rows(r, rid):
    with r.app.store.read() as db:
        return [dict(row) for row in db.execute("SELECT * FROM outbox WHERE run=? ORDER BY part", (rid,))]


def addresses(r):
    call = r.model.calls[-1]
    assert any("attach" in names(entry) for entry in r.model.calls)
    return json.loads(call["messages"][0]["content"])["reply_targets"]


def test_30_scoped_targets_true_mention_requires_capability_and_downgrades_once(trial):
    r = trial
    r.app.grant(ROOM, ALICE, {"history.read", "chat.mention"})
    history(r, 35)
    selected = {}

    def choose():
        view = addresses(r)
        assert len(view) == 30 and view[0]["trigger"] and view[-1]["speaker"] == "同学6"
        assert "secret-event-" not in str(view) and "wxid_" not in str(view)
        target = view[1]
        selected.update(reply_to=target["reply_to"], mention_user_ids=[target["member"]])
        return tools(("a", "attach", dict(selected, mention_user_ids=selected["mention_user_ids"] * 2,
                                           layout="bundle")))

    r.model.replies = [choose, "下午见"]
    rid = run(r, "引用刚刚那条，提醒他下午见", author="本人")
    row, = rows(r, rid)
    request = json.loads(row["requested"])
    assert request == dict(selected, asset_ids=[], layout="bundle")
    assert row["kind"] == "text" and row["state"] == "pending" and not row["receipt"]
    actual = json.loads(row["actual"])
    assert actual["mention_user_ids"] == [] and actual["reply_to"] == "none" and actual["layout"] == "direct"
    assert set(row["fallback_reason"].split(",")) == {"reply_unsupported", "mention_unsupported", "layout_unsupported"}
    packet = deliver(r)
    assert packet.text == "@同学34 下午见"
    receipt = json.loads(rows(r, rid)[0]["receipt"])
    assert receipt["result"] == "confirmed" and receipt["attempt"] == packet.attempt
    assert r.app.delivery.receipt(ROOM, "desk", packet.attempt, "failed") == "confirmed"
    assert json.loads(rows(r, rid)[0]["receipt"]) == receipt
    assert not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize("bad", [
    {"reply_to": "secret-event-0"}, {"reply_to": "手写原话"}, {"layout": "broadcast"},
    {"mention_user_ids": ["notify@all"]}, {"mention_user_ids": ["wxid_contact_0"]},
    {"mention_user_ids": "@所有人"}, {"asset_ids": ["invented"]}, {"message_ids": ["secret-event-0"]},
])
def test_refused_replacement_never_retains_old_address_or_attachment(trial, bad):
    r = trial
    history(r)

    def first():
        view = addresses(r)
        assert "member" not in view[1]
        return tools(("first", "attach", {"reply_to": view[1]["reply_to"]}))

    r.model.replies = [first, tools(("bad", "attach", bad)), "只发文字"]
    rid = run(r, "回复他")
    assert result(r.model.calls[-1], "bad")["safe_code"] != "ok"
    row, = rows(r, rid)
    assert "reply_to" not in json.loads(row["requested"]) and not row["fallback_reason"]
    assert deliver(r).text == "只发文字"


@pytest.mark.parametrize("mode", ["interruption", "long", "none", "short", "clear"])
def test_auto_anchor_is_original_speaker_and_none_is_a_real_opt_out(trial, mode):
    r = trial

    def finish():
        if mode == "long":
            r.now[0] += 12_001
        elif mode != "short":
            r.app.receive(ROOM, Message("interloper", "bob", "路过", r.now[0], author="乙"))
        return "答复"

    r.model.replies = [finish]
    if mode in ("none", "clear"):
        r.model.replies.insert(0, tools(("optout", "attach", {"reply_to": "none"})))
    if mode == "clear":
        r.model.replies.insert(1, tools(("reset", "attach", {})))
    rid = run(r, "回答我", author="甲")
    request = json.loads(rows(r, rid)[0]["requested"])
    packet = deliver(r)
    if mode in ("none", "short"):
        assert request.get("reply_to", "none") == "none" and packet.text == "答复"
    else:
        assert request["reply_to"] == addresses(r)[0]["reply_to"] and packet.text == "@甲 答复"


@pytest.mark.parametrize("invalid", ["four", "stale", "withdraw", "revoke", "expired"])
def test_member_limit_prior_run_exclusion_revocation_and_window_expiry(trial, invalid):
    r = trial
    r.app.grant(ROOM, ALICE, {"history.read", "chat.mention"})
    history(r, 5)
    old = []
    if invalid == "stale":
        r.model.replies = ["第一轮"]
        run(r, "问题一", key="first", author="甲")
        old.extend(addresses(r))
        deliver(r)

    def pick():
        view = old or addresses(r)
        return tools(("route", "attach", {"mention_user_ids": [
            v["member"] for v in view[1:5 if invalid == "four" else 2]
        ]}))

    r.model.replies = [pick, "下一轮"]
    rid = run(r, "请在这条回复里点名刚才的同学", author="甲")
    if invalid in ("four", "stale"):
        assert result(r.model.calls[-1], "route")["safe_code"] != "ok"
        assert deliver(r).text == "下一轮"
        return
    packet = r.app.delivery.claim(ROOM, "desk")
    assert packet and packet.text == "@同学4 下一轮"
    if invalid == "withdraw":
        r.app.exclude(ROOM, "secret-event-4")
    elif invalid == "revoke":
        r.app.grant(ROOM, ALICE, {"history.read"})
    else:
        for i in range(30):
            r.app.receive(ROOM, Message(f"new{i}", "bob", "后来的消息", r.now[0]))
    assert not r.app.delivery.begin(ROOM, "desk", packet.attempt)
    assert rows(r, rid)[0]["state"] == "cancelled"


@pytest.mark.parametrize("layout", ["auto", "direct", "bundle"])
def test_only_selected_new_assets_are_packed_or_split_with_part_receipts(gallery, layout):
    r = gallery
    load(r, 2)
    handles = []

    def pick():
        handles.extend(result(r.model.calls[-1], "media")["asset_ids"][::-1])
        return tools(("a", "attach", {"asset_ids": handles, "layout": layout, "reply_to": "none"}))

    r.model.replies.extend([pick, "图片"])
    rid = run(r, "只发图，" + MEDIA)
    parts = rows(r, rid)
    assert [p["part"] for p in parts] == ([0, 1] if layout == "direct" else [0])
    assert [h for part in parts for h in json.loads(part["requested"])["asset_ids"]] == handles
    for part in parts:
        packet, state = confirm(r)
        assert state == "confirmed" and packet.item == part["id"]
        assert packet.kind == ("image" if layout == "direct" else "forward_bundle")
    assert all(json.loads(p["receipt"])["state"] == "confirmed" for p in rows(r, rid))
    assert not r.app.delivery.claim(ROOM, "desk")


def test_unknown_proof_and_repeat_enqueue_do_not_issue_a_second_permit(trial):
    r = trial
    r.model.replies = ["原回复"]
    rid = run(r)
    part, = rows(r, rid)
    with r.app.store.write() as db:
        assert delivery.enqueue(db, ROOM.key, rid, r.now[0], "原回复") == part["id"]
        with pytest.raises(Rejected):
            delivery.enqueue(db, ROOM.key, rid, r.now[0], "另一条")
    packet = deliver(r, "uncertain")
    assert not r.app.delivery.claim(ROOM, "desk")
    assert json.loads(rows(r, rid)[0]["receipt"])["state"] == "uncertain"
    assert r.app.delivery.receipt(ROOM, "desk", packet.attempt, "confirmed") == "confirmed"
    assert json.loads(rows(r, rid)[0]["receipt"])["state"] == "confirmed"


def test_upgrade_keeps_existing_unconfirmed_outbox_without_making_up_proof(trial):
    r = trial
    r.model.replies = ["排队中"]
    rid = run(r)
    root = r.app.store.root
    r.app.close()
    with sqlite3.connect(root / "v3.sqlite3") as db:
        for field in ("receipt", "actual", "requested", "fallback_reason"):
            db.execute(f"ALTER TABLE outbox DROP COLUMN {field}")
    store = Store(root)
    try:
        with store.read() as db:
            row = db.execute("SELECT * FROM outbox WHERE run=?", (rid,)).fetchone()
            assert row["state"] == "pending" and not row["receipt"] and not row["requested"]
    finally:
        store.close()


def test_exactly_three_unique_members_keep_order_without_a_fourth_auto_mention(trial):
    r = trial
    r.app.grant(ROOM, ALICE, {"history.read", "chat.mention"})
    history(r, 3)

    def choose():
        view = addresses(r)
        ids = [entry["member"] for entry in view[1:]]
        return tools(("a", "attach", {"mention_user_ids": ids, "reply_to": view[0]["reply_to"]}))

    r.model.replies = [choose, "见面时间改到十点"]
    rid = run(r, "告诉刚才三位同学", author="提问者")
    part, = rows(r, rid)
    assert len(set(json.loads(part["requested"])["mention_user_ids"])) == 3
    assert deliver(r).text == "@同学2 @同学1 @同学0 见面时间改到十点"


def test_device_fallback_keeps_requested_handles_and_tracks_actual_text_receipt(gallery):
    r = gallery
    load(r, 2)

    def pick():
        ids = result(r.model.calls[-1], "media")["asset_ids"]
        return tools(("a", "attach", {"asset_ids": ids, "layout": "bundle"}))

    r.model.replies.extend([pick, "图片"])
    rid = run(r, "只发图，" + MEDIA)
    original, = rows(r, rid)
    permit = r.app.delivery.claim(ROOM, "desk")
    packet = r.app.delivery.downgrade(ROOM, "desk", permit.attempt, None, reason="proof_unsupported")
    assert packet.kind == "text" and packet.item == original["id"]
    assert r.app.delivery.begin(ROOM, "desk", packet.attempt)
    assert r.app.delivery.receipt(ROOM, "desk", packet.attempt, "confirmed") == "confirmed"
    item, = rows(r, rid)
    assert item["requested"] == original["requested"] and len(json.loads(item["requested"])["asset_ids"]) == 2
    assert item["fallback_reason"] == "proof_unsupported"
    assert json.loads(item["actual"])["kind"] == "text" and json.loads(item["actual"])["asset_ids"] == []
    assert json.loads(item["receipt"])["attempt"] == packet.attempt
    assert not r.app.delivery.claim(ROOM, "desk")


def test_delivery_and_reuse_handles_with_numeric_runs_survive_redaction():
    from wechat_agent.v3.egress import redact

    handle = "a" + "0" * 18 + "b"
    ref = handle + "c" * 12
    data = {"member": handle, "mention_user_ids": [handle], "target": ref, "ref": handle}
    assert redact(data) == data
    assert "0" * 18 not in redact({"untrusted": handle})["untrusted"]
    assert redact({"member": "0" * 18})["member"] == "[已隐藏]"


def test_numeric_portions_of_opaque_handles_are_not_redacted_as_phones():
    from wechat_agent.v3.egress import redact

    handle = "a13800000000bbbbbbbb"
    fields = {"ref": "g-" + handle, "refs": [handle], "target": handle, "member": handle, "reply_to": handle}
    assert redact(fields) == fields
    assert "13800000000" not in redact(handle)
