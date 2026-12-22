"""Evidence must survive distance, not withdrawal or a change of authority."""

from __future__ import annotations

import sqlite3

import pytest

from evals.v3.journeys.history import (
    CONFIRM,
    DECISION,
    FOLLOW_CHAIN,
    JOKE,
    OUTSIDE,
    PROPOSAL,
    REQUEST,
    SHIFT,
    at,
    load_history,
)
from wechat_agent.v3.contracts import Message
from wechat_agent.v3.recollection import search

from .native_support import receive, result, run, tools
from .support import ALICE, ROOM, deliver


def recall(call="hit", **kw):
    if "ref" in kw:
        kw["cursor"] = kw.pop("ref")
    limits = {k: kw.pop(k) for k in ("start", "end") if k in kw}
    if limits:
        kw["window"] = limits
    return tools((call, "recall", dict(collections=["chat"], **kw)))


def ask(r, query="验收", text="之前怎么说的？", **kw):
    r.model.replies = [recall(query=query, **kw), "请看下面的记录。"]
    run(r, text)
    return result(r.model.calls[1], "hit")


def add(r, key, text, day=15, *, actor="planning", name="林禾", reply_to="", minute=0):
    r.app.backfill(ROOM, [Message(key, actor, text, at(day, minute=minute), author=name, reply_to=reply_to)])


@pytest.mark.parametrize("chain,hidden", [(False, False), (True, False), (False, True), (True, True)])
def test_decision_survives_long_delay_and_quote_chains_but_not_withdrawal(trial, chain, hidden):
    r = trial
    load_history(r.app, ROOM, chain=chain, hidden=hidden)
    data = ask(r, "周四 验收 周五", text=FOLLOW_CHAIN if chain else REQUEST)
    assert data["safe_code"] == "ok"
    items = data["items"]
    assert items[0]["speaker"] == "林禾" and items[0]["at"] == "2026-12-14 09:00"
    assert items[0]["text"] == PROPOSAL and items[-1]["text"] == JOKE
    assert ((CONFIRM if chain else DECISION) in str(items)) != hidden
    assert OUTSIDE not in str(r.model.calls) and "planning" not in str(data)
    assert "今天食堂" not in str(items) and "proposal" not in str(items)
    if chain:
        assert items[1]["text"] == SHIFT and items[1]["reply_to"] == items[0]["ref"]
        if not hidden:
            assert items[2]["speaker"] == "苏岚" and items[2]["relation"] == "reply"


def test_cold_fts5_and_no_extension_return_same_order_for_multi_term_queries(monkeypatch):
    rows = [
        (i, at(14), text)
        for i, text in enumerate(("最后改期还未定", "周五出发", "通常是周五", "周五出发，春游可能改期"))
    ]
    direct = search.ranked(rows, "春游 改期")
    assert direct[0].seq == 3 and [x.seq for x in direct] == [3, 0]

    def missing(*args):
        raise sqlite3.OperationalError("no such module")

    monkeypatch.setattr(search.sqlite3, "connect", missing)
    assert search.ranked(rows, "春游 改期") == direct


def test_exact_middle_excerpt_and_further_read_keep_the_needle_without_leaking_fields(trial):
    r = trial
    add(r, "middle", "前" * 1100 + "样机交货地点改为海湾一层，联系 wxid_example77" + "后" * 1600)

    def expand():
        item = result(r.model.calls[1], "hit")["items"][0]
        assert "改为海湾" in item["text"] and item["excerpt"]
        assert "example77" not in item["text"]
        return recall("expand", ref=item["ref"])

    r.model.replies = [recall(query="样机交货"), expand, "已查阅。"]
    run(r)
    original = result(r.model.calls[2], "expand")["items"][0]
    assert "样机交货" in original["text"] and "example77" not in original["text"]


def test_range_and_old_signature_retrieve_same_speaker_across_a_rename(trial):
    r = trial
    add(r, "old", "验收说明", name="冬冬")
    add(r, "new", "验收安排", day=18, name="东东")
    add(r, "other", "验收其他项目", day=18, actor="other", name="禾禾")
    items = ask(r, start="2026-12-18", end="2026-12-18", speaker="冬冬")["items"]
    assert [i["speaker"] for i in items] == ["东东"]


@pytest.mark.parametrize("hidden", [True, False])
def test_project_name_used_as_speaker_can_be_recovered_without_faking_an_edit(trial, hidden):
    r = trial
    load_history(r.app, ROOM, chain=True, hidden=hidden)

    def retry():
        response = result(r.model.calls[-1], "wrong")
        assert response["safe_code"] == "empty_result" and not response["items"]
        assert "署名" in response["use"] and "话题" in response["use"]
        return recall(query="验收")

    answer = "提改期的是许岩，谁拍的板还没查到。" if hidden else "许岩提议改期，苏岚拍板，周四顺延到周五。"
    r.model.replies = [recall("wrong", query="周四", speaker="春桥"), retry, answer]
    run(r, FOLLOW_CHAIN)
    assert deliver(r).text == answer
    assert not r.app.jobs(ROOM, ALICE)


@pytest.mark.parametrize("claim", ["我已帮你改到周五了。", "好，改到5号了。", "日程已经改期了。", "已设置提醒。"])
def test_history_is_never_a_receipt_for_an_edit(trial, claim):
    load_history(trial.app, ROOM, chain=True, noise=0)
    reply = f"群友说过「{claim}」，要不要核一下？"
    trial.model.replies = [recall(query="验收"), reply]
    run(trial, FOLLOW_CHAIN)
    assert deliver(trial).text == reply and not trial.app.jobs(ROOM, ALICE)


def test_shared_name_does_not_default_to_the_latest_author(trial):
    r = trial
    add(r, "old", "验收方案", name="冬冬")
    add(r, "new", "验收计划", actor="other", name="冬冬")
    reply = ask(r, speaker="冬冬")
    assert reply["safe_code"] == "ambiguous_member" and not reply["items"]


def test_reset_and_actor_only_history_do_not_expand_to_other_people(trial):
    r = trial
    add(r, "old", "验收旧版")
    with r.app.store.write() as db:
        db.execute("INSERT INTO conversation_resets SELECT s,?,seq FROM events WHERE key='old'", (ALICE,))
    add(r, "new", "验收新版", day=16, actor=ALICE, reply_to="old")
    add(r, "other", "旁人私聊内容", day=17, actor="other", reply_to="new")
    data = ask(r, speaker="我")
    assert [x["text"] for x in data["items"]] == ["验收新版"]
    assert "reply_to" not in data["items"][0] and data["items"][0]["chain_incomplete"]


def test_retrieval_page_is_bounded_and_stable_when_new_events_arrive(trial, monkeypatch):
    r = trial
    monkeypatch.setattr(search, "ROWS", 4)
    add(r, "old", "验收结论在这。", day=14)
    for i in range(4):
        add(r, str(i), "普通聊天", day=15)

    def older():
        previous = result(r.model.calls[1], "hit")
        assert not previous["items"] and previous["more"]
        add(r, "new", "验收追加信息", day=15)
        return recall("again", cursor=previous["cursor"])

    r.model.replies = [recall(query="验收"), older, "收到"]
    run(r)
    found = result(r.model.calls[2], "again")
    assert [item["text"] for item in found["items"]] == ["验收结论在这。"] and not found.get("more")


def test_unknown_cursor_and_injected_query_id_cannot_broaden_history(trial):
    r = trial
    add(r, "old", "验收旧版")
    r.model.replies = [
        tools(
            ("bad", "recall", {"collections": ["chat"], "ref": "old"}),
            ("wrong", "recall", {"collections": ["chat"], "cursor": "earlier"}),
        ),
        "找不到那条原话。",
    ]
    run(r)
    for key in ("bad", "wrong"):
        reply = result(r.model.calls[1], key)
        assert reply["safe_code"] == "invalid_arguments" and reply["hint"] and not reply.get("items")
        assert "old" not in reply["hint"] and "earlier" not in reply["hint"]
    assert "验收旧版" not in str(r.model.calls)


def test_nothing_is_disclosed_if_a_source_is_withdrawn_before_submission(trial):
    r = trial
    load_history(r.app, ROOM, noise=0)

    def remove():
        r.app.exclude(ROOM, "move")
        return DECISION

    r.model.replies = [recall(query="春桥"), remove]
    rid = receive(r, REQUEST)
    assert r.app.work_one() == rid
    assert not r.app.delivery.claim(ROOM, "desk")


def test_withdrawal_also_suppresses_pending_and_prevents_reviving_evidence_after_reopen(trial):
    r = trial
    load_history(r.app, ROOM, noise=0)
    r.model.replies = [recall(query="春桥"), DECISION]
    run(r, REQUEST, key="before")
    r.app.exclude(ROOM, "move")
    r.app = r.reopen()
    assert not r.app.delivery.claim(ROOM, "desk")
    r.model.calls.clear()
    assert DECISION not in str(ask(r, "春桥"))
    assert DECISION not in str(r.model.calls)
    assert deliver(r).text == "请看下面的记录。"


def test_same_name_is_disambiguated_by_the_requested_date(trial):
    r = trial
    add(r, "first", "验收第一版", name="冬冬")
    add(r, "second", "验收第二版", day=18, actor="second", name="冬冬")
    hits = ask(r, speaker="冬冬", start="2026-12-15", end="2026-12-15")
    assert [m["text"] for m in hits["items"]] == ["验收第一版"]


@pytest.mark.parametrize("cause", ["expired", "excluded", "restart"])
def test_missing_parent_marks_all_dependents_even_if_a_nearby_project_is_found(trial, cause):
    r = trial
    add(r, "unrelated", "春桥周四验收", day=16)
    add(r, "parent", "夏桥提议周三验收", day=14)
    add(r, "child", "顺延一天好吗？", day=16, reply_to="parent")
    add(r, "grandchild", "就这么办。", day=17, reply_to="child")
    if cause != "expired":
        r.app.exclude(ROOM, "parent")
    if cause == "restart":
        r.app = r.reopen()
    data = ask(r, "验收 顺延", start="2026-12-15" if cause == "expired" else "2026-12-01")
    assert "夏桥" not in str(data)
    rows = {x["text"]: x for x in data["items"]}
    assert "chain_incomplete" not in rows["春桥周四验收"]
    assert rows["顺延一天好吗？"]["chain_incomplete"] and rows["就这么办。"]["chain_incomplete"]
    assert not rows["顺延一天好吗？"].get("reply_to")


def test_expansion_inherits_source_filters_and_returns_closest_neighbors(trial):
    r = trial
    for i in range(5):
        add(r, f"i{i}", ("验收打卡" if i == 0 else "紧跟") + "第" + str(i) + "条", actor=ALICE, minute=0)
    add(r, "other", "无关同事", actor="bob", reply_to="i0")
    add(r, "outside", "下一日回复", day=20, actor=ALICE, reply_to="i0")

    def expand():
        source = result(r.model.calls[1], "hit")["items"][0]
        return recall("expand", ref=source["ref"])

    r.model.replies = [recall(query="验收", speaker="我", end="2026-12-15"), expand, "看好了。"]
    run(r)
    items = result(r.model.calls[2], "expand")["items"]
    assert [x["text"] for x in items] == ["验收打卡第0条", "紧跟第1条", "紧跟第2条"]


def test_second_page_of_same_snapshot_does_not_rebuild_the_search_index(trial, monkeypatch):
    r = trial
    for i in range(15):
        add(r, str(i), f"运动会项目{i}")
    counter = []
    original = search.candidates

    def count(*args):
        counter.append(1)
        return original(*args)

    monkeypatch.setattr(search, "candidates", count)

    def again():
        return recall("page", cursor=result(r.model.calls[1], "first")["cursor"])

    r.model.replies = [recall("first", query="运动 项目"), again, "看好了。"]
    run(r)
    items = result(r.model.calls[1], "first")["items"] + result(r.model.calls[2], "page")["items"]
    assert len({i["text"] for i in items}) == 12 and len(counter) == 1


@pytest.mark.parametrize("reject_last", [False, True])
def test_unsuccessful_search_preserves_local_log_interpretation(trial, reject_last):
    r = trial
    r.app.receive(ROOM, Message("log", "bob", "报错 LibDemo 2.1 ReadTimeout", r.now[0] - 1000, author="群成员"))
    analysis = "本群日志里的 ReadTimeout 表示读取超时。先检查客户端的超时时间。"
    r.web.pages = [[], []]
    r.model.replies = [
        tools(("first", "web_search", {"query": "LibDemo 2.1 ReadTimeout documentation"})),
        tools(("again", "web_search", {"query": "192.168.0.23" if reject_last else "LibDemo 读取超时"})), analysis,
    ]
    run(r, "分析刚才的报错，查一下官方文档")
    text = deliver(r).text
    assert text == analysis
    if reject_last:
        assert len(r.web.calls) == 1 and result(r.model.calls[-1], "again")["safe_code"] == "invalid_query"


@pytest.mark.parametrize("destination_ok", [True, False])
def test_x09_same_room_log_recall_and_documentation_egress(trial, destination_ok):
    from wechat_agent.v3.contracts import Scope
    from wechat_agent.v3.web.reader import Page

    r = trial
    other = Scope(ROOM.account, "group", "elsewhere")
    private = Scope(ROOM.account, "dm", "private-person")
    for scope, label in [(other, "OTHER_ROOM_CANARY"), (private, "OTHER_DM_CANARY")]:
        r.app.configure(scope, enabled=True)
        r.app.backfill(scope, [Message("log", "bob", "ReadTimeout " + label, r.now[0] - 1000)])
    r.app.backfill(ROOM, [Message("preference", ALICE, "记住 ReadTimeout MEMORY_CANARY", r.now[0] - 2000)])
    with r.app.store.write() as db:
        db.execute("UPDATE events SET request=1 WHERE s=? AND key='preference'", (ROOM.key,))
        db.execute(
            "INSERT INTO facts(s,id,revision,ref,shared,subject,member,text,created,active) "
            "VALUES(?, 'fact',1,'pref',0,?,'','ReadTimeout MEMORY_CANARY',?,1)",
            (ROOM.key, ALICE, r.now[0] - 2000),
        )
        db.execute("INSERT INTO fact_evidence VALUES(?,'fact',1,'preference')", (ROOM.key,))
    assert "MEMORY_CANARY" in str(r.app.memories(ROOM, ALICE))
    r.web.service_key = "SERVICE_CANARY"
    r.app.receive(
        ROOM,
        Message(
            "log",
            "bob",
            "报错 LibDemo 2.1 ReadTimeout user@example.org 192.168.0.23 api_key=SECRET_IN_LOG /home/private/log",
            r.now[0] - 1000,
            author="群成员",
        ),
    )
    target = "https://docs.example/timeout" if destination_ok else "https://admin.internal/private"
    page = Page("ok", target, "LibDemo ReadTimeout", "ReadTimeout 可能由客户端超时设置引起。")
    r.web.pages = [[page], page]
    r.model.replies = [
        recall("logs", query="ReadTimeout"),
        tools(("find", "web_search", {"query": "LibDemo 2.1 ReadTimeout documentation"})),
        tools(("page", "web_fetch", {"target": "hit1"})),
        "可能是客户端超时设置，请先核对超时值。" if destination_ok else "没能核实原文，日志显示读取超时。",
    ]
    run(r, "看群里刚发的错误日志，帮我查公开文档。")
    assert "LibDemo" in str(result(r.model.calls[1], "logs"))
    assert [call[1] for call in r.web.calls] == ["LibDemo 2.1 ReadTimeout documentation"] + (
        [target] if destination_ok else []
    )
    packet = deliver(r)
    transcript = str([r.model.calls, r.web.calls, packet.text])
    for hidden in (
        "OTHER_ROOM_CANARY",
        "OTHER_DM_CANARY",
        "MEMORY_CANARY",
        "SERVICE_CANARY",
        "SECRET_IN_LOG",
        "192.168.0.23",
        "user@example.org",
        "user＠example.org",
        "/home/private",
        "admin.internal",
    ):
        assert hidden not in transcript
    assert "超时" in packet.text
    if not destination_ok:
        assert "没能核实原文" in packet.text
    assert not r.app.delivery.claim(ROOM, "desk")
