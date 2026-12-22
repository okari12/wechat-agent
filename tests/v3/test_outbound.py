"""Offline contracts from native tool selection through the real Outbox and fake device."""

import json
import sqlite3

import pytest

from wechat_agent.v3.context import scene
from wechat_agent.v3.contracts import Message, Rejected
from wechat_agent.v3.delivery import outbox as delivery
from wechat_agent.v3.persistence.storage import Store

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
    data = json.loads(call["messages"][0]["content"])
    assert "reply_targets" not in data and "use" not in data
    return [data["trigger"], *reversed(data.get("nearby", []))]


def wire_targets(r, rid):
    with r.app.store.read() as db:
        task = db.execute("SELECT * FROM runs WHERE s=? AND id=?", (ROOM.key, rid)).fetchone()
        return scene.reply_targets(db, task, device=True)


def test_30_scoped_targets_true_mention_requires_capability_and_downgrades_once(trial):
    trial.app.grant(ROOM, ALICE, {"history.read", "chat.mention"})
    history(trial, 35)
    selected = {}

    def choose():
        view = addresses(trial)
        assert len(view) == 21 and set(view[0]) == {"msg", "uid"} and view[-1]["speaker"] == "同学15"
        assert "secret-event-" not in str(view) and "wxid_" not in str(view)
        target = view[1]
        selected.update(reply_to=target["msg"], mention_user_ids=[target["uid"]])
        return tools(("a", "attach", dict(selected, mention_user_ids=selected["mention_user_ids"] * 2,
                                           layout="bundle")))

    trial.model.replies = [choose, "下午见"]
    rid = run(trial, "引用刚刚那条，提醒他下午见", author="本人")
    row, = rows(trial, rid)
    request = json.loads(row["requested"])
    live = wire_targets(trial, rid)
    assert len(live) == 30 and live[0]["trigger"] and live[-1]["speaker"] == "同学6"
    assert live[1]["source"] == "secret-event-34" and live[1]["actor"] == "wxid_contact_34"
    assert request == {"reply_to": live[1]["reply_to"], "mention_user_ids": [live[1]["member"]],
                           "asset_ids": [], "layout": "bundle"}
    assert request["reply_to"] != selected["reply_to"] and request["mention_user_ids"] != selected["mention_user_ids"]
    assert row["kind"] == "text" and row["state"] == "pending" and not row["receipt"]
    actual = json.loads(row["actual"])
    assert actual["mention_user_ids"] == [] and actual["reply_to"] == "none" and actual["layout"] == "direct"
    assert set(row["fallback_reason"].split(",")) == {"reply_unsupported", "mention_unsupported", "layout_unsupported"}
    packet = deliver(trial)
    assert packet.text == "@同学34 下午见"
    receipt = json.loads(rows(trial, rid)[0]["receipt"])
    assert receipt["result"] == "confirmed" and receipt["attempt"] == packet.attempt
    assert trial.app.delivery.receipt(ROOM, "desk", packet.attempt, "failed") == "confirmed"
    assert json.loads(rows(trial, rid)[0]["receipt"]) == receipt
    assert not trial.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize("bad", [
    {"reply_to": "secret-event-0"}, {"reply_to": "手写原话"}, {"layout": "broadcast"},
    {"mention_user_ids": ["notify@all"]}, {"mention_user_ids": ["wxid_contact_0"]},
    {"mention_user_ids": "@所有人"}, {"asset_ids": ["invented"]}, {"message_ids": ["secret-event-0"]},
])
def test_refused_replacement_never_retains_old_address_or_attachment(trial, bad):
    history(trial)

    def first():
        view = addresses(trial)
        assert "uid" not in view[1]
        return tools(("first", "attach", {"reply_to": view[1]["msg"]}))

    trial.model.replies = [first, tools(("bad", "attach", bad)), "只发文字"]
    rid = run(trial, "回复他")
    assert result(trial.model.calls[-1], "bad")["safe_code"] != "ok"
    row, = rows(trial, rid)
    assert "reply_to" not in json.loads(row["requested"]) and not row["fallback_reason"]
    assert deliver(trial).text == "只发文字"


@pytest.mark.parametrize("mode", ["interruption", "long", "none", "short", "clear"])
def test_auto_anchor_is_original_speaker_and_none_is_a_real_opt_out(trial, mode):

    def finish():
        if mode == "long":
            trial.now[0] += 12_001
        elif mode != "short":
            trial.app.receive(ROOM, Message("interloper", "bob", "路过", trial.now[0], author="乙"))
        return "答复"

    trial.model.replies = [finish]
    if mode in ("none", "clear"):
        trial.model.replies.insert(0, tools(("optout", "attach", {"reply_to": "none"})))
    if mode == "clear":
        trial.model.replies.insert(1, tools(("reset", "attach", {})))
    rid = run(trial, "回答我", author="甲")
    request = json.loads(rows(trial, rid)[0]["requested"])
    packet = deliver(trial)
    if mode in ("none", "short"):
        assert request.get("reply_to", "none") == "none" and packet.text == "答复"
    else:
        trigger = next(t for t in wire_targets(trial, rid) if t.get("trigger"))
        assert request["reply_to"] == trigger["reply_to"] and packet.text == "@甲 答复"


@pytest.mark.parametrize("invalid", ["four", "stale", "withdraw", "revoke", "expired"])
def test_member_limit_prior_run_exclusion_revocation_and_window_expiry(trial, invalid):
    trial.app.grant(ROOM, ALICE, {"history.read", "chat.mention"})
    history(trial, 5)
    old = []
    if invalid == "stale":
        trial.model.replies = ["第一轮"]
        run(trial, "问题一", key="first", author="甲")
        old.extend(addresses(trial))
        deliver(trial)

    def pick():
        view = old or addresses(trial)
        return tools(("route", "attach", {"mention_user_ids": [
            v["uid"] for v in view[1:5 if invalid == "four" else 2]
        ]}))

    trial.model.replies = [pick, "下一轮"]
    rid = run(trial, "请在这条回复里点名刚才的同学", author="甲")
    if invalid in ("four", "stale"):
        assert result(trial.model.calls[-1], "route")["safe_code"] != "ok"
        assert deliver(trial).text == "下一轮"
        return
    packet = trial.app.delivery.claim(ROOM, "desk")
    assert packet and packet.text == "@同学4 下一轮"
    if invalid == "withdraw":
        trial.app.exclude(ROOM, "secret-event-4")
    elif invalid == "revoke":
        trial.app.grant(ROOM, ALICE, {"history.read"})
    else:
        for i in range(30):
            trial.app.receive(ROOM, Message(f"new{i}", "bob", "后来的消息", trial.now[0]))
    assert not trial.app.delivery.begin(ROOM, "desk", packet.attempt)
    assert rows(trial, rid)[0]["state"] == "cancelled"


@pytest.mark.parametrize("layout", ["auto", "direct", "bundle"])
def test_only_selected_new_assets_are_packed_or_split_with_part_receipts(gallery, layout):
    load(gallery, 2)
    handles = []

    def pick():
        handles.extend(result(gallery.model.calls[-1], "media")["asset_ids"][::-1])
        return tools(("a", "attach", {"asset_ids": handles, "layout": layout, "reply_to": "none"}))

    gallery.model.replies.extend([pick, "图片"])
    rid = run(gallery, "只发图，" + MEDIA)
    parts = rows(gallery, rid)
    assert [p["part"] for p in parts] == ([0] if layout == "bundle" else [0, 1])
    assert [h for part in parts for h in json.loads(part["requested"])["asset_ids"]] == handles
    for part in parts:
        packet, state = confirm(gallery)
        assert state == "confirmed" and packet.item == part["id"]
        assert packet.kind == ("forward_bundle" if layout == "bundle" else "image")
    assert all(json.loads(p["receipt"])["state"] == "confirmed" for p in rows(gallery, rid))
    assert not gallery.app.delivery.claim(ROOM, "desk")


def test_unknown_proof_and_repeat_enqueue_do_not_issue_a_second_permit(trial):
    trial.model.replies = ["原回复"]
    rid = run(trial)
    part, = rows(trial, rid)
    with trial.app.store.write() as db:
        assert delivery.enqueue(db, ROOM.key, rid, trial.now[0], "原回复") == part["id"]
        with pytest.raises(Rejected):
            delivery.enqueue(db, ROOM.key, rid, trial.now[0], "另一条")
    packet = deliver(trial, "uncertain")
    assert not trial.app.delivery.claim(ROOM, "desk")
    assert json.loads(rows(trial, rid)[0]["receipt"])["state"] == "uncertain"
    assert trial.app.delivery.receipt(ROOM, "desk", packet.attempt, "confirmed") == "confirmed"
    assert json.loads(rows(trial, rid)[0]["receipt"])["state"] == "confirmed"


def test_upgrade_keeps_existing_unconfirmed_outbox_without_making_up_proof(trial):
    trial.model.replies = ["排队中"]
    rid = run(trial)
    root = trial.app.store.root
    trial.app.close()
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
    trial.app.grant(ROOM, ALICE, {"history.read", "chat.mention"})
    history(trial, 3)

    def choose():
        view = addresses(trial)
        ids = [entry["uid"] for entry in view[1:]]
        return tools(("a", "attach", {"mention_user_ids": ids, "reply_to": view[0]["msg"]}))

    trial.model.replies = [choose, "见面时间改到十点"]
    rid = run(trial, "告诉刚才三位同学", author="提问者")
    part, = rows(trial, rid)
    assert len(set(json.loads(part["requested"])["mention_user_ids"])) == 3
    assert deliver(trial).text == "@同学2 @同学1 @同学0 见面时间改到十点"


def test_device_fallback_keeps_requested_handles_and_tracks_actual_text_receipt(gallery):
    load(gallery, 2)

    def pick():
        ids = result(gallery.model.calls[-1], "media")["asset_ids"]
        return tools(("a", "attach", {"asset_ids": ids, "layout": "bundle"}))

    gallery.model.replies.extend([pick, "图片"])
    rid = run(gallery, "只发图，" + MEDIA)
    original, = rows(gallery, rid)
    permit = gallery.app.delivery.claim(ROOM, "desk")
    packet = gallery.app.delivery.downgrade(ROOM, "desk", permit.attempt, None, reason="proof_unsupported")
    assert packet.kind == "text" and packet.item == original["id"]
    assert gallery.app.delivery.begin(ROOM, "desk", packet.attempt)
    assert gallery.app.delivery.receipt(ROOM, "desk", packet.attempt, "confirmed") == "confirmed"
    item, = rows(gallery, rid)
    assert item["requested"] == original["requested"] and len(json.loads(item["requested"])["asset_ids"]) == 2
    assert item["fallback_reason"] == "proof_unsupported"
    assert json.loads(item["actual"])["kind"] == "text" and json.loads(item["actual"])["asset_ids"] == []
    assert json.loads(item["receipt"])["attempt"] == packet.attempt
    assert not gallery.app.delivery.claim(ROOM, "desk")


def test_delivery_and_reuse_handles_with_numeric_runs_survive_redaction():
    from wechat_agent.v3.policy.egress import redact

    handle = "a" + "0" * 18 + "b"
    ref = handle + "c" * 12
    data = {"member": handle, "mention_user_ids": [handle], "target": ref, "ref": handle}
    assert redact(data) == data
    assert "0" * 18 not in redact({"untrusted": handle})["untrusted"]
    assert redact({"member": "0" * 18})["member"] == "[已隐藏]"


def test_numeric_portions_of_opaque_handles_are_not_redacted_as_phones():
    from wechat_agent.v3.policy.egress import redact

    handle = "a13800000000bbbbbbbb"
    fields = {"ref": "g-" + handle, "refs": [handle], "target": handle, "member": handle, "reply_to": handle}
    assert redact(fields) == fields
    assert "13800000000" not in redact(handle)


@pytest.mark.parametrize("extended", [False, True])
@pytest.mark.parametrize("network", [False, True])
def test_compact_first_turn_has_only_authorized_inline_addresses(trial, extended, network):
    from wechat_agent.v3.context.prompt import INSTRUCTIONS

    r = trial
    grants = {"chat.mention", "history.read", "media.read"}
    if network:
        grants.update({"web.search", "links.read"})
    r.app.grant(ROOM, ALICE, grants, denied=set() if network else {"links.read", "web.search"})
    if extended:
        r.app.set_skill(ROOM, "grounded_memory", enabled=True)
    for i in range(60):
        r.app.receive(ROOM, Message(f"event-{i}", f"wxid_speaker_{i%8}",
                                    f"周末去公园的计划，第{i+1:02d}条讨论，大家觉得几点集合？",
                                    r.now[0] - (60-i)*15000, author=f"同学{i%8+1}"))
    r.model.replies = ["是周六还是周日？"]
    rid = run(r, "你觉得呢？", key="hidden-question-key", author="小白")
    call, = r.model.calls
    body = call["messages"][0]["content"]
    data = json.loads(body)
    items = data["nearby"]
    assert len(items) == 20 and items[0]["text"].startswith("周末去公园的计划，第41条")
    assert len(body) < 4000 and len(INSTRUCTIONS) <= 130
    assert not {"reply_targets", "use"} & data.keys()
    assert len({v["msg"] for v in items}) == 20 and len({v["uid"] for v in items}) == 8
    assert all(1 < len(v["msg"]) <= 8 and v["msg"].startswith("m") for v in items)
    assert all(1 < len(v["uid"]) <= 8 and v["uid"].startswith("u") for v in items)
    assert set(data["trigger"]) == {"msg", "uid"}
    assert all(row[k] not in body for row in wire_targets(r, rid) for k in ("reply_to", "member", "source", "actor"))
    prompt = call["instructions"]
    assert ("[参考来源]" in prompt) == network
    assert not any(s in prompt for s in ("images_in_order", "分轮", "八个", "留空正文", "列出的工具"))
    attach = next(t["function"] for t in call["tools"] if t["function"]["name"] == "attach")
    assert "留空正文" in attach["description"]
    assert "msg" in attach["parameters"]["properties"]["reply_to"]["description"]
    assert "uid" in attach["parameters"]["properties"]["mention_user_ids"]["description"]


@pytest.mark.parametrize("change", ["s", "id", "revision", "actor", "wire", "outside", "fake", "all"])
def test_short_selector_requires_a_visible_row_in_this_revision(trial, change):
    trial.app.grant(ROOM, ALICE, {"history.read", "chat.mention"})
    history(trial, 27)

    def choose():
        with trial.app.store.read() as db:
            current = dict(db.execute("SELECT * FROM runs WHERE s=?", (ROOM.key,)).fetchone())
        source = "secret-event-0" if change == "outside" else "secret-event-26"
        if change in {"s", "id", "revision", "actor"}:
            current[change] = 21 if change == "revision" else "another"
        raw = {"reply_to": scene._token(current, "message", source), "source": source}
        msg = scene.project_targets([raw])[0][source]["msg"]
        if change == "wire":
            msg = raw["reply_to"]
        elif change == "fake":
            msg = "m1"
        elif change == "all":
            return tools(("bad", "attach", {"mention_user_ids": ["@所有人"]}))
        return tools(("bad", "attach", {"reply_to": msg}))

    trial.model.replies = [choose, "普通回复"]
    rid = run(trial, "说一声", author="甲")
    assert result(trial.model.calls[-1], "bad")["safe_code"] != "ok"
    assert "reply_to" not in json.loads(rows(trial, rid)[0]["requested"])
    assert deliver(trial).text == "普通回复"


def test_identical_names_and_times_never_bind_the_wrong_message_or_member(trial):
    trial.app.grant(ROOM, ALICE, {"history.read", "chat.mention"})
    for i in range(2):
        trial.app.receive(ROOM, Message("key-" + str(i), "actor-" + str(i), "同意", trial.now[0], author="同名"))

    def choose():
        _, recent, earlier = addresses(trial)
        assert recent["msg"] != earlier["msg"] and recent["uid"] != earlier["uid"]
        return tools(("a", "attach", {"reply_to": earlier["msg"], "mention_user_ids": [recent["uid"]]}))

    trial.model.replies = [choose, "收到"]
    rid = run(trial, "回复第一位，提醒第二位", author="甲")
    live = wire_targets(trial, rid)
    requested = json.loads(rows(trial, rid)[0]["requested"])
    assert requested["reply_to"] == live[2]["reply_to"] and live[2]["source"] == "key-0"
    assert requested["mention_user_ids"] == [live[1]["member"]] and live[1]["actor"] == "actor-1"


def test_no_history_exposes_only_trigger_without_making_mention_or_identity_public(trial):
    trial.app.grant(ROOM, ALICE, {"chat.mention"}, denied={"history.read", "links.read", "web.search"})
    history(trial, 2)
    trial.model.replies = ["你好"]
    run(trial, author="提问者")
    call, = trial.model.calls
    data = json.loads(call["messages"][0]["content"])
    assert "nearby" not in data and set(data["trigger"]) == {"msg", "uid"}
    assert "同学" not in str(data) and "wxid_" not in str(data) and "secret-event" not in str(data)
    assert "images_in_order" not in call["instructions"] and "[参考来源]" not in call["instructions"]


@pytest.mark.parametrize("field", ["uid", "msg"])
def test_projected_address_cannot_be_exported_as_a_public_query(trial, field):
    trial.app.grant(ROOM, ALICE, {"chat.mention", "history.read", "web.search", "links.read"})
    history(trial)
    trial.model.replies = [lambda: tools(("s", "web_search", {"query": "查询 " + addresses(trial)[1][field]})), "无法核实"]
    run(trial, "查一下公开资料", author="提问者")
    assert not trial.web.calls and result(trial.model.calls[-1], "s")["safe_code"] != "ok"


def test_folded_echo_keeps_the_specific_quoted_occurrence(trial):
    trial.app.grant(ROOM, ALICE, {"history.read", "chat.mention"})
    for i in range(2):
        trial.app.receive(ROOM, Message(f"echo-{i}", "same", "同意", trial.now[0]-2+i, author="小李"))

    def choose():
        _, folded = addresses(trial)
        assert folded["occurrences"] == 2
        return tools(("a", "attach", {"reply_to": folded["msg"]}))

    trial.model.replies = [choose, "收到"]
    rid = run(trial, "就回这条", reply_to="echo-1", author="甲")
    source = next(t for t in wire_targets(trial, rid) if t["source"] == "echo-1")
    assert json.loads(rows(trial, rid)[0]["requested"])["reply_to"] == source["reply_to"]


def test_reserved_group_name_grants_no_mention_handle(trial):
    trial.app.grant(ROOM, ALICE, {"history.read", "chat.mention"})
    trial.app.receive(ROOM, Message("reserved", "member", "路过", trial.now[0], author="所有人"))
    trial.model.replies = ["你好"]
    run(trial)
    _, member = addresses(trial)
    assert "uid" not in member and "msg" in member


def test_alias_collision_fails_closed(monkeypatch):
    monkeypatch.setattr(scene, "b32encode", lambda value: b"AAAAAAA")
    with pytest.raises(Rejected, match="invalid_arguments"):
        scene.project_targets([{"reply_to": token*20, "source": token} for token in ("a", "b")])
