"""Answers to missing-source questions keep the persona but gain no factual authority."""

from __future__ import annotations

import json

import pytest

from wechat_agent.v3.contracts import Message
from wechat_agent.v3.public_reader import Page

from .native_support import FETCH, LINK, SEARCH, WALL, result, run, tools
from .support import ALICE, ROOM, deliver
from .test_shares import URL
from .test_shares import web as web  # noqa: PLC0414


def automatic(r, page, draft):
    r.app.set_persona(ROOM, name="小安", style="简洁好奇，不要客套")
    r.app.set_web(ROOM, enabled=True, auto=True)
    r.reader.response = page
    r.model.replies = [draft]
    rid = r.app.receive(ROOM, Message("wall", ALICE, URL, r.now[0]))
    assert rid and r.app.work_one() == rid
    if isinstance(page, TimeoutError):
        r.now[0] += 700
        assert r.app.work_one() == rid
    return deliver(r).text


@pytest.mark.parametrize(
    "page, code, text",
    [
        (
            Page("login_required", URL, "不可见标题", "假正文"),
            "login_required",
            "这页得登录，我进不去。贴张截图？",
        ),
        (
            Page("restricted", URL, "不可见标题", "假正文"),
            "restricted",
            "这篇访问受限，发段原文给我看看？",
        ),
        (TimeoutError("private-error"), "read_timeout", "页面超时了，我还没读到正文。"),
        (Page("unreadable", URL), "unreadable", "我这儿打不开，贴几段过来吧。"),
    ],
)
def test_auto_uses_only_safe_status_and_persona(web, page, code, text):
    assert automatic(web, page, text) == text
    assert len(web.model.calls) == 1
    call = web.model.calls[0]
    data = json.loads(call["messages"][0]["content"])
    observation = data["previous_observations"][0]["result"]
    assert observation.get("status", observation["safe_code"]) == code and data["style"]["name"] == "小安"
    assert not observation.get("items")
    assert all(s not in str(call) for s in [URL, "假正文", "不可见标题", "private-error"])


@pytest.mark.parametrize(
    "bad",
    [
        "",
        '{"text":"没读到"}',
        lambda: (_ for _ in ()).throw(RuntimeError("not-for-user")),
    ],
)
def test_empty_invalid_or_sensitive_output_does_not_escape(web, bad):
    answer = automatic(web, Page("restricted", URL), bad)
    assert answer and "not-for-user" not in answer and bad != answer


@pytest.mark.parametrize(
    "text",
    [
        "返回了 403，换个能打开的链接吧？",
        "哎，我只看到登录页……发个第 2 段截图给我也行。",
        "你说的「v3.1.6.0」我还核实不了；能给个出处吗？",
    ],
)
def test_error_is_an_observation_not_a_punctuation_or_numeric_filter(web, text):
    assert automatic(web, Page("restricted", URL), text) == text
    assert len(web.model.calls) == 1


def test_native_no_evidence_preserves_style_and_does_not_duplicate_disclaimer(trial):
    r = trial
    r.web.pages = [WALL]
    note = "这页我打不开。把截图丢过来？"
    r.model.replies = [FETCH, note]
    run(r, "帮我读一下 " + LINK)
    observation = result(r.model.calls[-1], "read")
    assert observation["safe_code"] == "access_wall" and "hint" in observation
    assert deliver(r).text == note and len(r.model.calls) == 2


def test_search_failure_after_retry_keeps_model_wording(trial):
    r = trial
    r.web.pages = [[], []]
    note = "换了个词，也没找到靠谱的结果。"
    r.model.replies = [
        SEARCH,
        tools(("retry", "web_search", {"query": "planet Beijing"})),
        note,
    ]
    run(r, "帮我查一下北京的行星")
    assert deliver(r).text == note and len(r.web.calls) == 2
