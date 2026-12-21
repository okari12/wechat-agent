"""Actual adapter decoding, nested slots and delivery with synthetic material only."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from adapters.windows_wechat.v3.messages import Directory, decode
from evals.v3.desktop_fixture import row
from wechat_agent.v3.activity import diagnostics
from wechat_agent.v3.app import Message

from .native_support import names, run
from .support import ALICE, ROOM, deliver, failed_delivery
from .test_media import images, offer, picture, put

AUDIT = "帮我对一下这份团建账，能确认的先加起来，还缺哪张票告诉我。"
DIRECTORY = Directory({ROOM.account: ("助手",), ALICE: ("甲",), "bob": ("乙",)})
ANSWER = "能核实的小计80元。餐费64元在外层文字和收据里是同一笔，另有停车16元。还缺内层第一张出租车票。"


def forwarded(r, *, actor=ALICE, server="8765", prefix=""):
    xml = (
        "<msg><appmsg><type>19</type><recorditem><recordinfo><datalist>"
        '<dataitem datatype="1"><datadesc>'
        + prefix
        + "聚餐64元，转发里的餐票是这一笔。内层第一张是出租车票。</datadesc></dataitem>"
        '<dataitem datatype="17"><recordinfo><datalist>'
        + '<dataitem datatype="2"><datasize>120</datasize></dataitem>' * 3
        + "</datalist></recordinfo></dataitem></datalist></recordinfo></recorditem></appmsg></msg>"
    )
    item = decode(
        ROOM,
        row(xml, type="聊天记录", create_time=r.now[0] // 1000, server_id=server, sender_username=actor),
        DIRECTORY,
    )
    assert tuple(item.images) == ("2.1", "2.2", "2.3")
    assert r.app.receive(ROOM, item) is None
    return item.key, r.app.media.tickets(ROOM, item.key)


def receipts(r, one, two, *, actor=ALICE, prefix=""):
    r.app.set_media(ROOM, enabled=True)
    key, tickets = forwarded(r, actor=actor, prefix=prefix)
    r.app.media.unavailable(ROOM, tickets[0]["ticket"])
    put(r, tickets[1]["ticket"], one)
    put(r, tickets[2]["ticket"], two)
    return key


def data(call):
    first = call["messages"][0]["content"]
    return json.loads(first if isinstance(first, str) else first[0]["text"])


@pytest.mark.parametrize("quote", [False, True])
def test_nested_material_boundaries_and_original_order(trial, quote):
    r = trial
    record = receipts(r, picture("red"), picture("green"))
    put(r, offer(r, "somebody", actor="bob"), picture("blue"))
    r.app.receive(ROOM, Message("other", "bob", "我还有一张58元的票", r.now[0]))
    r.model.replies = [ANSWER]
    rid = run(r, AUDIT, reply_to=record if quote else "")
    view = data(r.model.calls[0])
    assert "images_in_order" in r.model.calls[0]["instructions"]
    assert "64元" in view["forwarded_material"] and "2.1" in view["forwarded_material"]
    assert view["images_in_order"] == [{"ordinal": 2, "path": "2.2"}, {"ordinal": 3, "path": "2.3"}]
    assert view["image_slots"][0] == {"ordinal": 1, "path": "2.1", "state": "unavailable"}
    assert view["missing_images"] == 1 and images(r.model.calls[0]) == [(255, 0, 0), (0, 128, 0)]
    assert "58元" not in str(view) and not names(r.model.calls[0]) & {
        "schedule",
        "voice",
        "memory",
        "sticker",
    }
    assert not r.web.calls
    assert "80元" in deliver(r).text and not r.app.delivery.claim(ROOM, "desk")
    with r.app.store.read() as db:
        current = db.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone()
        issue = diagnostics.summary(db, current)
    assert issue["status"] == "partial"
    assert issue["steps"][0]["safe_code"] == "incomplete_material"
    assert "64元" not in str(issue)


def test_byte_identical_copies_count_as_one_material_and_retain_both_slots(trial):
    r = trial
    receipts(r, picture("green"), picture("green"))
    r.model.replies = ["两张一样。"]
    run(r, AUDIT)
    view = data(r.model.calls[-1])
    assert view["image_slots"][2]["same_as"] == 2 and view["missing_images"] == 1
    assert len(images(r.model.calls[-1])) == 1
    assert "第1张" in deliver(r).text


def test_quoted_long_record_with_disabled_vision_preserves_the_end_of_the_text(trial):
    r = trial
    key = receipts(r, picture(), picture(), prefix="旧通知" * 2400)
    r.app.native_read = replace(r.app.native_read, image_in=False)
    r.model.replies = ["只看到文字，已核实小计为餐费64元。"]
    run(r, AUDIT, reply_to=key)
    view = data(r.model.calls[0])
    assert "64元" in view["forwarded_material"] and view["text_incomplete"]
    assert view["image_gap"] == "vision_unavailable" and "image_url" not in str(view)
    assert "images_in_order" in r.model.calls[0]["instructions"] and "缺失不猜" in r.model.calls[0]["instructions"]
    assert "64元" in deliver(r).text


def test_image_only_partial_cannot_turn_into_a_complete_claim(trial):
    r = trial
    key = receipts(r, picture(), picture())
    r.model.replies = ["已全部核实，票据齐全。"] * 2
    run(r, AUDIT, reply_to=key)
    assert len(r.model.calls) == 2
    text = deliver(r).text
    assert "齐全" not in text and "第1张" in text


def test_never_choose_a_bystanders_unquoted_record_or_guess_between_two_cards(trial):
    r = trial
    r.app.set_media(ROOM, enabled=True)
    forwarded(r, actor="bob")
    r.model.replies = ["请引用那条聊天记录。"]
    run(r, AUDIT)
    assert "forwarded_material" not in data(r.model.calls[0])
    deliver(r)
    forwarded(r, server="9011")
    forwarded(r, server="9012")
    run(r, AUDIT, key="second")
    failed_delivery(r, "ambiguous_record")
    assert len(r.model.calls) == 1


def test_newer_card_from_another_sender_does_not_select_our_old_record(trial):
    r = trial
    r.app.set_media(ROOM, enabled=True)
    forwarded(r)
    forwarded(r, actor="bob", server="10009")
    run(r, "算下乙刚发的这份团建账")
    failed_delivery(r, "ambiguous_record")
    assert not r.model.calls


@pytest.mark.parametrize(
    "note,viewable",
    [("图里的票也算上，只回我小计", True), ("只看文字，不要读图片", False), ("仅看文字", False)],
)
def test_display_format_and_material_permission_are_independent(trial, note, viewable):
    r = trial
    key = receipts(r, picture("green"), picture("blue"))
    r.model.replies = ["可确认小计64元。"]
    run(r, note, reply_to=key)
    call = r.model.calls[0]
    assert isinstance(call["messages"][0]["content"], list) is viewable
    text = deliver(r).text
    assert ("2.1" in text) is viewable


def test_wrong_all_present_claim_never_hides_the_actual_missing_address(trial):
    r = trial
    receipts(r, picture(), picture())
    r.model.replies = ["票都对上了，一张不缺，合计80元", "已核实小计80元。"]
    run(r, AUDIT)
    text = deliver(r).text
    assert "一张不缺" not in text and "小计80" in text and "2.1" in text


@pytest.mark.parametrize("use_quote", [True, False])
def test_reset_fences_the_record_and_fallback_readers_too(trial, use_quote):
    r = trial
    key = receipts(r, picture(), picture(), prefix="旧说明")
    with r.app.store.write() as db:
        db.execute(
            "INSERT INTO conversation_resets SELECT s,?,seq FROM events WHERE s=? AND key=?",
            (ALICE, ROOM.key, key),
        )
    r.model.replies = ["请重新发一下。"]
    run(r, "看看刚才的图" if not use_quote else AUDIT, reply_to=key if use_quote else "")
    assert "旧说明" not in str(r.model.calls[0]) and "data:image" not in str(r.model.calls[0])
    assert "forwarded_material" not in data(r.model.calls[0])


def test_explicit_quote_of_a_visible_forward_is_limited_to_that_one_record(trial):
    r = trial
    key = receipts(r, picture(), picture(), actor="bob", prefix="本次报销")
    forwarded(r, server="1044", prefix="无关卡片")
    r.model.replies = [ANSWER]
    run(r, AUDIT, reply_to=key)
    view = data(r.model.calls[0])
    assert "本次报销" in view["forwarded_material"] and "无关卡片" not in str(view)
    assert "2.1" in deliver(r).text
