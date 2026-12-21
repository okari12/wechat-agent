"""Live public context preserves attribution without reopening a device or expanding private views."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from wechat_agent.v3.app import Message
from wechat_agent.v3.context import scene
from wechat_agent.v3.knowledge import window

from .native_support import names, run
from .support import ALICE, ROOM, deliver
from .test_archive_images import describe
from .test_media import photos as photos  # noqa: PLC0414


def active(r):
    r.app.set_skill(ROOM, "grounded_memory", enabled=True)
    r.app.native_read = replace(r.app.native_read, actions=True)
    return r


def recent(r):
    with r.app.store.read() as db:
        through = db.execute("SELECT max(seq) FROM events WHERE s=?", (ROOM.key,)).fetchone()[0]
        test = {"actor": ALICE, "s": ROOM.key, "anchor": r.now[0], "through_seq": through}
        return scene.nearby(db, test)


def test_bound_window_has_stable_reply_handles_and_never_merges_two_people(trial):
    r = active(trial)
    for i in range(53):
        r.app.receive(ROOM, Message(f"raw-{i}", "account1", str(i), r.now[0] - 100 + i, author="阿蓝"))
    r.app.receive(ROOM, Message("a", "account1", "同意", r.now[0] - 43, author="阿蓝", reply_to="raw-51"))
    r.app.receive(ROOM, Message("b", "account1", "同意", r.now[0] - 40, author="阿蓝", reply_to="raw-51"))
    r.app.receive(ROOM, Message("c", "account2", "同意", r.now[0] - 20, author="蓝叶", reply_to="raw-1"))
    data = recent(r)
    assert len(data) == 19  # 20 visible messages with one folded repeat
    assert data[-2]["occurrences"] == 2 and data[-1]["speaker"] == "蓝叶"
    assert data[-2]["reply_to"] == data[-4]["ref"]
    assert data[-1]["quote_unavailable"]
    assert "raw-" not in str(data) and "account" not in str(data)
    tail = data[-2:]
    window.detach_missing(tail)
    assert "reply_to" not in tail[0] and tail[0]["quote_unavailable"]


def test_visible_media_caption_is_qualified_and_can_be_revoked(photos):
    r = photos
    r.app.set_skill(ROOM, "grounded_memory", enabled=True)
    r.app.set_media(ROOM, enabled=True, indexing="new")
    describe(r, "img")
    deliver(r)
    row = recent(r)[-1]
    assert row["text"] == "[图片]" and row["image_description"] == "白板上写着月报截止日期"
    assert "ask-img" not in str(row)
    r.app.exclude(ROOM, "ask-img")
    row = recent(r)[-1]
    assert "image_description" not in row and row["missing_description"]
    r.app.grant(ROOM, ALICE, {"history.read"}, denied={"media.read"})
    assert recent(r) == []


def test_personal_assessment_never_requests_group_gossip_as_material(trial):
    r = active(trial)
    r.app.receive(ROOM, Message("g", "another", "他写的代码真是不行啊", r.now[0] - 100, author="松子"))
    r.model.replies = ["需要了解具体的工作产出。"]
    run(r, "结合我的工作，评价一下我实际的能力")
    body = json.loads(r.model.calls[0]["messages"][0]["content"])
    assert "nearby" not in body and "recall" not in names(r.model.calls[0])
    assert "代码" not in str(r.model.calls)


@pytest.mark.parametrize("setting", ["memory", "archive"])
def test_only_enabled_views_offer_references(trial, setting):
    r = active(trial)
    r.app.receive(ROOM, Message("one", "member", "甲", r.now[0], author="知知"))
    assert recent(r)[0]["ref"] == "n1"
    r.app.set_skill(ROOM, setting, enabled=False)
    rows = recent(r)
    assert all("ref" not in row for row in rows)
    if setting == "archive":
        assert not rows


@pytest.mark.parametrize("member,keyword", [("海风", "计划验收"), ("SeaBreeze", "周末验收")])
def test_archive_can_resolve_a_verified_alias_and_a_nonliteral_topic(rig, member, keyword):
    from .support import ask

    r = rig
    r.app.set_skill(ROOM, "grounded_memory", enabled=True)
    r.app.grant(ROOM, ALICE, {"history.read"})
    r.app.receive(
        ROOM,
        Message(
            "event",
            "local0",
            "计划验收在周末",
            r.now[0],
            author="海风",
            group_card="海风",
            nickname="SeaBreeze",
        ),
    )
    r.app.receive(ROOM, Message("other", "local1", "计划验收其他项目", r.now[0], author="松鼠"))
    ask(r, "q", "海风之前说过哪天交付？", {"action": "history", "member": member, "keyword": keyword})
    text = deliver(r).text
    assert "计划验收在周末" in text and "其他项目" not in text
    if keyword == "周末验收":
        assert "未逐字命中" in text
    ask(r, "bad", "海风之前说过啥？", {"action": "history", "member": "松鼠", "keyword": keyword})
    assert "其他项目" not in deliver(r).text


def test_grounded_identity_never_falls_back_to_the_last_member_with_a_duplicate_name(rig):
    from .support import ask

    r = rig
    r.app.set_skill(ROOM, "grounded_memory", enabled=True)
    r.app.grant(ROOM, ALICE, {"history.read"})
    for person in ("one", "two"):
        r.app.receive(
            ROOM, Message("e" + person, person, "周末见", r.now[0], author="木木", group_card="木木")
        )
    ask(r, "q", "木木说了啥", {"action": "history", "member": "木木"})
    assert "周末见" not in deliver(r).text


def same_name_replies(r):
    for i, (actor, author, text, reply) in enumerate(
        [
            ("planner_a", "阿青", "周四开会", ""),
            ("planner_b", "阿蓝", "周五开会", ""),
            ("member_north", "小林", "同意", "source-0"),
            ("member_south", "小林", "同意", "source-1"),
        ]
    ):
        r.app.receive(
            ROOM, Message(f"source-{i}", actor, text, r.now[0] - 100 + i, author=author, reply_to=reply)
        )


@pytest.mark.parametrize("extended", [True, False])
@pytest.mark.parametrize("target", [2, 3])
def test_quoted_identical_reply_selects_the_right_member_and_parent(trial, extended, target):
    r = active(trial) if extended else trial
    same_name_replies(r)
    r.model.replies = ["他同意这项安排。"]
    run(r, "他同意的哪天？", reply_to=f"source-{target}")
    body = json.loads(r.model.calls[0]["messages"][0]["content"])
    quote, rows = body["quote"], body["nearby"]
    assert quote["text"] == "同意" and quote["author"] == "小林"
    assert rows[2]["member_ref"] != rows[3]["member_ref"]
    assert quote["member_ref"] == rows[target]["member_ref"]
    assert quote["ref"] == rows[target]["ref"] and quote["reply_to"] == rows[target - 2]["ref"]
    assert all(k not in str(body) for k in ("source-", "member_north", "member_south", "planner_a"))
    kept = rows[-2:]
    window.detach_missing(kept, quote)
    assert "reply_to" not in quote and quote["quote_unavailable"]
    window.detach_missing([], quote)
    assert "ref" not in quote and "member_ref" not in quote


@pytest.mark.parametrize("mode", ["no_history", "parent_deleted", "quoted_deleted", "archive_off"])
def test_quote_cannot_restore_excluded_content_or_disclose_a_hidden_parent(trial, mode):
    r = active(trial)
    same_name_replies(r)
    if mode == "no_history":
        r.app.grant(ROOM, ALICE, set(), denied={"history.read"})
    elif mode == "archive_off":
        r.app.set_skill(ROOM, "archive", enabled=False)
    else:
        r.app.exclude(ROOM, "source-0" if mode == "parent_deleted" else "source-2")
    r.model.replies = ["没有看到可核实的原话。"]
    run(r, "他同意的哪天？", reply_to="source-2")
    body = json.loads(r.model.calls[0]["messages"][0]["content"])
    if mode != "quoted_deleted":
        assert "周四" not in str(body)
    if mode == "parent_deleted":
        assert "reply_to" not in body["quote"] and body["quote"]["quote_unavailable"]
    if mode in ("no_history", "quoted_deleted"):
        assert body["quote_unavailable"] and "quote" not in body
        assert not body.get("nearby") and not body.get("turns") and "recall" not in names(r.model.calls[0])
        assert "小林" not in str(body) and "周五" not in str(body)
    if mode == "archive_off":
        assert "ref" not in body.get("quote", {}) and "nearby" not in body


@pytest.mark.parametrize("receipt", ["confirmed", "uncertain"])
def test_first_ever_bot_answer_can_be_quoted_only_after_actual_confirmation(trial, receipt):
    r = trial
    r.model.replies = ["第一份答案", "跟进"]
    run(r, "第一条")
    d = r.app.delivery
    first = d.claim(ROOM, "desk")
    assert d.begin(ROOM, "desk", first.attempt)
    d.receipt(ROOM, "desk", first.attempt, receipt, reply_item=first.item if receipt == "confirmed" else None)
    run(r, "你这句是什么意思", key="followup", reply_to=first.item)
    body = json.loads(r.model.calls[1]["messages"][0]["content"])
    if receipt == "confirmed":
        assert body["quote"]["text"] == "第一份答案" and not body.get("quote_unavailable")
    else:
        assert body["quote_unavailable"] and "第一份答案" not in str(body)
