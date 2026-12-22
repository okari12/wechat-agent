"""Consent, evidence spans and read purpose across real native turns and deliveries."""

from dataclasses import replace

import pytest

from wechat_agent.v3.app import Message

from .native_support import result, run, tools
from .support import ALICE, ROOM, deliver

READ = tools(("lookup", "recall", {"collections": ["memory"]}))


@pytest.fixture
def book(trial):
    r = trial
    r.app.native_read = replace(r.app.native_read, actions=True)
    r.app.set_skill(ROOM, "grounded_memory", enabled=True)
    return r


# Scripted native calls, with explicit evidence from each example.
def entry(slot, value, evidence=None):
    return {"slot": slot, "value": value, "evidence": evidence or value}


def plan(body, op="save"):
    samples = {
        "记住这个群梗：流星吃花卷": entry("joke", "流星吃花卷"),
        "记住本群已经决定周四在北厅开会": entry("decision", "周四在北厅开会"),
        "记住我喜欢短回复": entry("length", "简短", "喜欢短回复"),
        **{"记住我喜欢" + tea: entry("likes", "喜欢" + tea, "我喜欢" + tea) for tea in ("茶", "红茶", "喝红茶")},
    }
    entries = {"entries": [samples[body]]} if op == "save" else {}
    return tools(("note", "memory", dict(op=op, **entries)))


def save(r, key, body, action="save", **kw):
    r.model.replies = [plan(body, action), "提交前的假回执"]
    rid = run(r, body, key, **kw)
    status = r.app.status(ROOM, ALICE, rid)
    answer = deliver(r).text
    assert status["reason"] == "record_memory", (status, answer)
    assert "假回执" not in answer
    return answer


def read(r, key, text, answer="只能参考已确认的信息。", actor=ALICE):
    args = {"collections": ["decisions" if actor != ALICE else "memory"]}
    if text == "给我接个群梗":
        args["drawer"] = "meme"
    r.model.replies = [tools(("lookup", "recall", args)), answer]
    rid = r.app.receive(ROOM, Message(key, actor, text, r.now[0], True))
    assert r.app.work_one() == rid
    assert not r.web.calls
    return result(r.model.calls[-1], "lookup"), deliver(r).text


def test_meme_is_own_only_and_never_factual_or_for_attribution(book):
    save(book, "a", "记住这个群梗：流星吃花卷")
    assert book.app.memories(ROOM, ALICE)[0]["drawer"] == "meme"
    facts, answer = read(book, "b", "我平时喜欢吃什么？", "我没找到你确认过的偏好。")
    assert facts["items"] == [] and "花卷" not in answer
    joke, answer = read(book, "c", "给我接个群梗", "流星来吃花卷了")
    assert joke["items"][0]["text"] == "流星吃花卷" and "闲聊" in joke["hint"]
    assert answer == "流星来吃花卷了"
    book.model.replies = ["要评估工作表现，需要具体的例子。"]
    run(book, "结合我的工作评价我能力", "d")
    assert "花卷" not in str(book.model.calls[-1])


def test_shared_decisions_need_permission_and_room_history(book):
    body = "记住本群已经决定周四在北厅开会"
    book.model.replies = [plan(body), "无权限"]
    rid = run(book, body, "a")
    assert book.app.status(ROOM, ALICE, rid)["reason"] == "memory_forbidden"
    assert "权限" in deliver(book).text
    book.app.grant(ROOM, ALICE, {"history.read", "memory.manage"})
    save(book, "b", body, author="阿蓝")
    assert not book.app.memories(ROOM, ALICE)
    assert book.app.memories(ROOM, ALICE, shared=True)[0]["text"] == "周四在北厅开会"
    book.app.grant(ROOM, "bob", {"history.read"})
    data, _ = read(book, "c", "本群之前的决定是什么？", actor="bob")
    assert data["category"] == "decision" and data["items"][0]["speaker"] == "阿蓝"


def test_quote_cannot_authorize_someone_elses_write_or_veto(book):
    save(book, "tea", "记住我喜欢茶")
    book.model.replies = [tools(("v", "memory", {"op": "forget"})), "失败"]
    rid = book.app.receive(
        ROOM, Message("veto", "bob", "忘掉这条", book.now[0], True, reply_to="tea")
    )
    assert book.app.work_one() == rid
    assert book.app.status(ROOM, "bob", rid)["reason"] == "stale_fact"
    assert book.app.memories(ROOM, ALICE)[0]["text"] == "喜欢茶"
    book.model.replies = [plan("记住我喜欢红茶"), "失败"]
    run(book, "记住我喜欢红茶", "own-directive", reply_to="tea")
    assert {m["text"] for m in book.app.memories(ROOM, ALICE)} == {"喜欢茶", "喜欢红茶"}
    assert not book.app.memories(ROOM, "bob")
