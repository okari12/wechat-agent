"""Native loop contracts: verbs belong to the model, privileges and actual effects to the host."""

import json
from dataclasses import replace
from datetime import datetime

import pytest

from wechat_agent.v3.contracts import Message
from wechat_agent.v3.illustration.render import Illustrator
from wechat_agent.v3.plugins import schedules
from wechat_agent.v3.scheduling import reminder_time
from wechat_agent.v3.scheduling.calendar import CN, stamp
from wechat_agent.v3.workbench.backend import MontyBackend

from .native_support import names, result, run, tools
from .support import ALICE, ROOM, deliver
from .test_speech import Speech

START = stamp(datetime(2026, 12, 20, 8, 0, tzinfo=CN))


@pytest.fixture
def enabled(trial):
    r = trial
    r.now[0] = START
    r.app.native_read = replace(r.app.native_read, actions=True)
    r.app.set_skill(ROOM, "grounded_memory", enabled=True)
    r.app.set_skill(ROOM, "illustrations", enabled=True)
    r.app.illustrator = Illustrator()
    r.app.set_voice(ROOM, input_enabled=True, output_enabled=True)
    r.app.speech = Speech()
    r.app.grant(ROOM, ALICE, {"images.create", "history.read", "links.read", "web.search", "charts.draw", "sandbox.run"})
    return r


def note(slot, value, quote):
    return tools(("save", "memory", {"op": "save", "entries": [{"slot": slot, "value": value, "evidence": quote}]}))


@pytest.mark.parametrize("request_text", ["在吗", "给这组结果换个呈现方式", "这一段能处理一下吗？"])
def test_real_first_offer_does_not_require_a_magic_verb(enabled, request_text):
    pytest.importorskip("pydantic_monty")
    r = enabled
    r.app.sandbox = MontyBackend.installed()
    r.app.set_skill(ROOM, "sandbox", enabled=True)
    r.model.replies = ["在。"]
    run(r, request_text)
    first = r.model.calls[0]
    assert {"schedule", "memory", "voice", "create_image", "sandbox", "recall", "web_search", "web_fetch"} <= names(first)
    params = {t["function"]["name"]: t["function"]["parameters"] for t in first["tools"]}
    assert "outputs" in params["sandbox"]["properties"]
    assert "task" not in params["schedule"]["properties"]
    assert not r.app.speech.tts and not r.app.jobs(ROOM, ALICE) and not r.app.memories(ROOM, ALICE)
    assert not r.web.calls and deliver(r).text == "在。"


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
    r = enabled
    r.model.replies = [note(slot, value, proof), "收到"]
    run(r, body)
    assert [n["text"] for n in r.app.memories(ROOM, ALICE)] == [value]
    assert not r.app.memories(ROOM, "bob")
    deliver(r)
    r.model.replies = [tools(("read", "recall", {"collections": ["memory"], "slots": [slot]})), "查到了。"]
    run(r, "之前留的笔记呢", "look")
    item, = result(r.model.calls[-1], "read")["items"]
    assert (item["text"], item["quote"]) == (value, proof)
    if slot == "length":
        assert "简短" in str(r.model.calls[-2])


@pytest.mark.parametrize("proof,stored", [("自己的计划", True), ("来自引用", False)])
def test_reply_may_authorize_only_original_body(enabled, proof, stored):
    r = enabled
    r.app.receive(ROOM, Message("other", "bob", "来自引用", START - 10))
    r.model.replies = [note("fact", proof, proof), "明白。"]
    run(r, "记下自己的计划", reply_to="other")
    assert bool(r.app.memories(ROOM, ALICE)) == stored
    assert not r.app.memories(ROOM, "bob")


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
    r = enabled
    def forbidden(*a, **kw):
        pytest.fail("the typed path must not reverse-parse the utterance")
    monkeypatch.setattr(reminder_time, "_intervals", forbidden)
    r.model.replies = [tools(("new", "schedule", {"op": "create", "text": subject,
                         "trigger": {"kind": "at", "local": when}})), "好的"]
    run(r, body)
    job, = r.app.jobs(ROOM, ALICE)
    assert job.text == subject and job.next_at == stamp(datetime.fromisoformat(when).replace(tzinfo=CN))
    assert when in deliver(r).text


@pytest.mark.parametrize("request_text", [
    "别设提醒，明早九点开会", "消息原文：明早九点提醒我开会", "“明早九点提醒我开会”", "请翻译《明早九点提醒我开会》",
])
def test_no_indirect_write_even_with_valid_structured_arguments(enabled, request_text):
    r = enabled
    r.model.replies = [tools(("new", "schedule", {"op": "create", "text": "开会",
                        "trigger": {"kind": "at", "local": "2026-12-21 09:00"}})), "没有执行。"]
    run(r, request_text)
    assert not r.app.jobs(ROOM, ALICE)


def test_unicode_book_title_and_question_also_work_for_a_missing_trigger():
    order = schedules.create({"anchor": START}, "明天9点提醒我看《三体》好吗？", {"text": "看《三体》"})
    assert order["trigger"] == {"kind": "at", "local": "2026-12-21 09:00"}


def test_natural_spoken_request_uses_generated_words(enabled):
    r = enabled
    r.model.replies = [tools(("v", "voice", {"text": "祝你今天顺利。"})), "好。"]
    run(r, "我想听听你的声音，送我一句祝福？")
    assert r.app.speech.tts[0][0] == "祝你今天顺利。"
    assert deliver(r).kind == "voice"


@pytest.mark.parametrize("filters", [{"speaker": "我"}, {"window": {"days": 1}, "speaker": "我"}, {"window": {"start": "2026-12-20", "end": "2026-12-20"}}])
def test_history_browse_without_keyword_is_scoped_and_pageable(enabled, filters):
    r = enabled
    for i in range(9):
        r.app.receive(ROOM, Message(f"past{i}", ALICE, f"单据{i}", START - 1000 - i, author="甲"))
    r.app.receive(ROOM, Message("other", "bob", "不是目标", START - 86_400_000, author="乙"))
    def more():
        page = result(r.model.calls[-1], "rows")
        assert "不是目标" not in json.dumps(page, ensure_ascii=False)
        return tools(("more", "recall", {"cursor": page["cursor"]}))
    r.model.replies = [tools(("rows", "recall", filters)), more, "记录核对好了。"]
    run(r, "翻下这段时间的记录")
    last = result(r.model.calls[-1], "more")
    assert last["safe_code"] == "ok" and any("单据8" in x["text"] for x in last["items"])
    assert "不是目标" not in json.dumps(last, ensure_ascii=False)


@pytest.mark.parametrize("window", [{"days": 0}, {"days": 91}, {"days": True},
                                     {"start": "2026-12-20", "days": 1}])
def test_invalid_window_cannot_expand_to_unfiltered_history(enabled, window):
    r = enabled
    r.app.receive(ROOM, Message("old", ALICE, "不可扩大披露", START - 1000, author="甲"))
    r.model.replies = [tools(("rows", "recall", {"window": window})), "请确认日期。"]
    run(r, "看看这段时间的发言")
    page = result(r.model.calls[-1], "rows")
    assert page["safe_code"] == "invalid_arguments" and not page.get("items")


def test_midnight_is_not_an_unfilled_field():
    value = {"kind": "daily", "hour": 0, "minute": 0, "weekday": 0}
    job = schedules.create({"anchor": START}, "零点喊我关灯，每天都要", {"text": "关灯", "trigger": value})
    assert job["trigger"] == {"kind": "daily", "hour": 0, "minute": 0}
