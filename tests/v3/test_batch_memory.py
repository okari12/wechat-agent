"""Slice 1B-2. Real scheduler, SQLite and Outbox with a scripted native model."""

import json

from wechat_agent.v3.app import Message
from wechat_agent.v3.policy import quota

from .native_support import ARTICLE, SEARCH, result, run, tools
from .support import ALICE, ROOM, deliver
from .test_grounded_memory import READ, entry
from .test_grounded_memory import book as book  # noqa: PLC0414

MEAL = entry("avoids", "不吃香菜")
WORK = entry("fact", "周三通常不在公司")
NOTE = "记下我不吃香菜，周三通常不在公司。"
def note(*entries, key="m"):
    return key, "memory", {"op": "save", "entries": list(entries)}


def set_limit(r, n):
    with r.app.store.write() as db:
        cfg = quota.limits(db, ROOM.key, r.app.budget)
        quota.configure(db, ROOM.key, r.app.budget, **dict(cfg, personal_facts=n))


def test_x06_forget_single_span_and_reject_bystander(book):
    book.model.replies = [tools(note(MEAL, WORK)), READ, "已伪造成功"]
    run(book, NOTE, "two")
    assert all(i["pending"] for i in result(book.model.calls[-1], "lookup")["items"])
    assert "伪造" not in deliver(book).text
    assert len(book.app.memories(ROOM, ALICE)) == 2
    book.model.replies = [tools(note(entry("fact", "能力差"))), "没有记录。"]
    book.app.receive(ROOM, Message("aside", "bob", "他能力差，大家都这么说，也替他记上", book.now[0], True))
    book.app.work_one()
    deliver(book)
    assert not book.app.memories(ROOM, "bob")
    book.model.replies = [READ, "周三不在。"]
    old = run(book, "我的时间安排？", "stale")

    def remove():
        items = result(book.model.calls[-1], "lookup")["items"]
        ref = next(i["ref"] for i in items if i["slot"] == "fact")
        return tools(("drop", "memory", {"op": "forget", "refs": [ref]}))

    book.model.replies = [READ, remove, tools(("check", "recall", {"collections": ["memory"]})), "已删全部"]
    run(book, "只忘掉周三的那一条", "forget")
    assert [x["text"] for x in result(book.model.calls[-1], "check")["items"]] == ["不吃香菜"]
    assert "已忘掉" in deliver(book).text
    assert book.app.status(ROOM, ALICE, old)["delivery"] != ["confirmed"]
    assert [x["text"] for x in book.app.memories(ROOM, ALICE)] == ["不吃香菜"]
    with book.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM memory_entries WHERE value LIKE '%周三%'").fetchone()
        assert db.execute("SELECT 1 FROM events WHERE key='two' AND NOT excluded").fetchone()


def test_projection_precedence_and_no_extra_authority(book):
    book.app.set_group_access(ROOM, defaults={"length": "详细", "order": "结论在前", "video_delivery": "link"})
    book.model.replies = [tools(note(entry("length", "简短", "精简点"), entry("video_delivery", "body", "优先发原视频"))), "保存"]
    run(book, "今后回答精简点，给我搜视频时优先发原视频", "pref")
    deliver(book)
    book.model.calls.clear()
    for who, video, length in ((ALICE, "body", "简短"), ("bob", "link", "详细")):
        book.app.grant(ROOM, who, {"web.search", "links.read"})
        book.web.pages = [[ARTICLE]]
        book.model.replies = [SEARCH, "周五能看到行星。"]
        rid = book.app.receive(ROOM, Message("online" + who, who, "查北京行星，这次不要发视频", book.now[0], True))
        assert book.app.work_one() == rid
        initial = book.model.calls[-2]
        payload = json.loads(initial["messages"][0]["content"])
        assert (payload["style"]["usual_length"] == length and payload["style"]["answer_order"] == "结论在前")
        assert ("不要发视频" in payload["request"] and "video_delivery" not in payload["style"])
        assert "优先发原视频" not in str(initial) and not getattr(book.web, "downloads", [])
        assert book.web.calls[-1][1] == "行星 北京"
        assert "周五" in deliver(book).text
        book.model.replies = ["好的。"]
        book.app.receive(ROOM, Message("pref" + who, who, "下次怎么发？", book.now[0], True))
        book.app.work_one()
        assert (json.loads(book.model.calls[-1]["messages"][0]["content"])["style"]["video_delivery"] == video)
        deliver(book)


def test_late_quota_rollback_preserves_verified_read(book):
    book.web.pages = [[ARTICLE]]

    def reduce():
        set_limit(book, 1)
        return "周五能看到行星。"

    book.model.replies = [SEARCH, tools(note(MEAL, WORK)), reduce]
    run(book, "搜索 北京 行星。" + NOTE)
    text = deliver(book).text
    assert "周五" in text and "没能保存" in text and "已记住" not in text
    assert not book.app.memories(ROOM, ALICE) and len(book.web.calls) == 1
