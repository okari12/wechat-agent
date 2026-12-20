"""Verify exact evidence through native turns and keep personal requests narrow."""

from dataclasses import replace

import pytest

from wechat_agent.v3.knowledge.purpose import Purpose

from .native_support import run, tools
from .support import ALICE, ROOM
from .test_grounded_memory import read, save


@pytest.fixture
def book(trial):
    trial.app.native_read = replace(trial.app.native_read, actions=True)
    trial.app.set_skill(ROOM, "grounded_memory", enabled=True)
    return trial


@pytest.mark.parametrize(
    "text", ["从现在起叫我小马", "以后叫我小马", "今后，请称呼我蓝莓"]
)
def test_address_source(book, text):
    save(book, "name", text)
    data, _ = read(book, "who", "你还记得怎么叫我吗？")
    (item,) = data["items"]
    assert item["quote"] == text
    assert item["text"] == text[-2:]


@pytest.mark.parametrize(
    "text", ["他说以后叫我小马", "以后叫我什么", "以后叫我小马哈哈"]
)
def test_no_indirect_address(book, text):
    book.model.replies = [
        tools(
            (
                "a",
                "memory",
                {
                    "op": "save",
                    "entries": [
                        {"slot": "address", "value": text[-2:], "evidence": text}
                    ],
                },
            )
        ),
        "不更改。",
    ]
    run(book, text)
    assert not book.app.memories(ROOM, ALICE)


def test_recommendation_has_only_own_taste(book):
    save(book, "like", "记住我喜欢喝红茶")
    save(book, "avoid", "记住我不吃辣")
    save(book, "name", "以后叫我青竹")
    for i, text in enumerate(("按上次口味推荐", "根据我之前的口味帮我选晚餐")):
        purpose = Purpose.of(text)
        assert not purpose.assessment and purpose.mode != "restricted"
        data, _ = read(book, str(i), text)
        assert {item["text"] for item in data["items"]} == {"喜欢喝红茶", "不吃辣"}
    data, _ = read(book, "other", "按上次口味推荐", actor="bob")
    assert not data["items"]


@pytest.mark.parametrize(
    "text",
    [
        "按他上次的口味推荐",
        "按上次口味推荐给小明",
        "按隔壁群我的口味推荐",
        "按我的口味评价我的人品",
        "评价一下我喜欢什么",
        "按上次推荐",
        "群里暂定的安排是什么",
    ],
)
def test_no_unscoped_lookup(book, text):
    save(book, "secret", "记住我喜欢喝红茶")
    book.model.calls.clear()
    book.model.replies = ["请具体说明。"]
    run(book, text, "question")
    assert "红茶" not in str(book.model.calls)


def test_ambiguous_wakeup_has_no_confirmed_name_or_time(book):
    book.model.replies = [tools(("wake", "schedule", {"op": "create", "text": "起床"})), "想几点起床？"]
    run(book, "从现在起叫我起床")
    assert not book.app.memories(ROOM, ALICE) and not book.app.jobs(ROOM, ALICE)
    assert "称呼" in str(book.model.calls[0]["tools"])
