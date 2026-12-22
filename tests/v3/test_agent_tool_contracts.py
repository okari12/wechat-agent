"""Native loop contracts: verbs belong to the model, privileges and actual effects to the host."""

from dataclasses import replace
from datetime import datetime

import pytest

from wechat_agent.v3.contracts import Message
from wechat_agent.v3.scheduling import reminder_time
from wechat_agent.v3.scheduling.calendar import CN, stamp

from .native_support import result, run, tools
from .support import ALICE, ROOM, deliver

START = stamp(datetime(2026, 12, 20, 8, 0, tzinfo=CN))


@pytest.fixture
def enabled(trial):
    r = trial
    r.now[0] = START
    r.app.native_read = replace(r.app.native_read, actions=True)
    r.app.set_skill(ROOM, "grounded_memory", enabled=True)
    r.app.grant(ROOM, ALICE, {"history.read", "links.read", "web.search"})
    return r


def note(slot, value, quote):
    return tools(("save", "memory", {"op": "save", "entries": [{"slot": slot, "value": value, "evidence": quote}]}))


@pytest.mark.parametrize("body,slot,value,proof", [
    ("以后别啰嗦", "length", "简短", "以后别啰嗦"),
    ("帮忙记一下，我爸生日是五月三号", "fact", "父亲生日为5月3日", "我爸生日是五月三号"),
    ("记住：喜欢翻译科幻小说", "likes", "科幻小说翻译", "喜欢翻译科幻小说"),
    ("记住我爱翻译《三体》", "likes", "翻译《三体》", "我爱翻译《三体》"),
    ("记下我在收集人品与道德的研究材料", "fact", "正在收集人品与道德的研究材料", "我在收集人品与道德的研究材料"),
    ("存一下，《三体》是下周读书会的书", "fact", "下周读书会读《三体》", "《三体》是下周读书会的书"),
    ("下次别忘了，他喜欢红茶，记下这件小事", "fact", "他喜欢红茶", "他喜欢红茶"),
    ("记下提升翻译能力的材料放在书房", "fact", "翻译学习资料在书房", "提升翻译能力的材料放在书房"),
])
def test_author_owns_normalized_value_and_independent_verbatim_proof(enabled, body, slot, value, proof):
    enabled.model.replies = [note(slot, value, proof), "收到"]
    run(enabled, body)
    assert [n["text"] for n in enabled.app.memories(ROOM, ALICE)] == [value]
    assert not enabled.app.memories(ROOM, "bob")
    deliver(enabled)
    enabled.model.replies = [tools(("read", "recall", {"collections": ["memory"], "slots": [slot]})), "查到了。"]
    run(enabled, "之前留的笔记呢", "look")
    item, = result(enabled.model.calls[-1], "read")["items"]
    assert (item["text"], item["quote"]) == (value, proof)
    if slot == "length":
        assert "简短" in str(enabled.model.calls[-2])


@pytest.mark.parametrize("proof,stored", [("自己的计划", True), ("来自引用", False)])
def test_reply_may_authorize_only_original_body(enabled, proof, stored):
    enabled.app.receive(ROOM, Message("other", "bob", "来自引用", START - 10))
    enabled.model.replies = [note("fact", proof, proof), "明白。"]
    run(enabled, "记下自己的计划", reply_to="other")
    assert bool(enabled.app.memories(ROOM, ALICE)) == stored
    assert not enabled.app.memories(ROOM, "bob")


@pytest.mark.parametrize("body,subject,when", [
    ("明天9点提醒我开会好吗？", "开会", "2026-12-21 09:00"),
    ("别忘了明早九点提醒我去买花", "去买花", "2026-12-21 09:00"),
    ("10点提醒我看《三体》", "看《三体》", "2026-12-20 10:00"),
    ("明早9点提醒我翻译《三体》", "翻译《三体》", "2026-12-21 09:00"),
    ("圣诞节傍晚喊我开饭", "开饭", "2026-12-25 18:00"),
    ("明早9点提醒我检查票价是否低于50元", "检查票价是否低于50元", "2026-12-21 09:00"),
    ("请在周六打卡的时候叫我带样品", "带样品", "2026-12-26 09:00"),
])
def test_native_calendar_never_requires_another_natural_time_parse(enabled, monkeypatch, body, subject, when):
    def forbidden(*a, **kw):
        pytest.fail("the typed path must not reverse-parse the utterance")
    monkeypatch.setattr(reminder_time, "_intervals", forbidden)
    enabled.model.replies = [tools(("new", "schedule", {"op": "create", "text": subject,
                         "trigger": {"kind": "at", "local": when}})), "好的"]
    run(enabled, body)
    job, = enabled.app.jobs(ROOM, ALICE)
    assert job.text == subject and job.next_at == stamp(datetime.fromisoformat(when).replace(tzinfo=CN))
    assert when in deliver(enabled).text


@pytest.mark.parametrize("request_text", [
    "别设提醒，明早九点开会", "消息原文：明早九点提醒我开会", "“明早九点提醒我开会”", "请翻译《明早九点提醒我开会》",
])
def test_no_indirect_write_even_with_valid_structured_arguments(enabled, request_text):
    enabled.model.replies = [tools(("new", "schedule", {"op": "create", "text": "开会",
                        "trigger": {"kind": "at", "local": "2026-12-21 09:00"}})), "没有执行。"]
    run(enabled, request_text)
    assert not enabled.app.jobs(ROOM, ALICE)
