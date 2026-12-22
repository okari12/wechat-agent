"""Stress the prompt seen by the provider, not just the archive before serialization."""

import json
from dataclasses import replace

import pytest

from wechat_agent.v3.policy.budget import Budget

from .native_support import ARTICLE, FETCH, LINK, names, result, run, tools
from .support import ALICE, ROOM, deliver

OTHER = "https://another.example.net/98"
REQUEST = f"读两篇，核对第一篇的中段通知和第二篇的结尾 {LINK} {OTHER}"


def pair(r):
    r.web.pages = [
        replace(
            ARTICLE,
            text="甲文开场"
            + "春风" * 500
            + "另见附件甲"
            + "春风" * 500
            + "中段通知租金取消"
            + "晴天" * 1000
            + "甲文收尾",
        ),
        replace(ARTICLE, url=OTHER, text="乙文开场" + "三月" * 2000 + "乙文收尾可退款"),
    ]
    return tools(("a", "web_fetch", {"target": "link1"}), ("b", "web_fetch", {"target": "link2"}))


@pytest.mark.parametrize("protocol", ["responses", "chat"])
def test_pressure_preserves_protocol_pairs_and_allows_local_reopen_with_no_second_download(trial, protocol):
    r = trial
    r.app.budget = Budget(window=26000)
    chat = protocol == "chat"
    r.app.native_read = replace(r.app.native_read, protocol=protocol, chat_continuation=chat)
    opaque = ({"type": "reasoning", "encrypted_content": "continuation-only"},)
    request = replace(pair(r), continuation=opaque, chat_continuation="chat-state")

    def expand():
        second = r.model.calls[-1]
        assert [m["role"] for m in second["messages"]] == ["user", "assistant", "tool", "tool"]
        _, assistant, a, b = second["messages"]
        assert [t["id"] for t in assistant["tool_calls"]] == [a["tool_call_id"], b["tool_call_id"]]
        if chat:
            assert assistant["reasoning_content"] == "chat-state" and "_response_items" not in assistant
        else:
            assert assistant["_response_items"] == opaque and "reasoning_content" not in assistant
        item = result(second, "a")["items"][0]
        assert item["coverage"] == "excerpt" and item["compacted"] and "中段通知租金" in item["text"]
        assert "另见附件甲" not in item["text"]
        assert "甲文开场" in item["text"] and "甲文收尾" in item["text"]
        assert item["ref"] == "link1" and item["citation"].endswith("/42")
        assert "乙文收尾可退款" in result(second, "b")["items"][0]["text"]
        key = item["expand_ref"]
        assert "web_fetch" in names(second)
        return tools(("reopen", "web_fetch", {"target": key}))

    r.model.replies = [request, expand, "第一篇中段通知租金取消，第二篇说可退款。"]
    rid = run(r, REQUEST)
    assert len(r.web.calls) == 2 and len(r.model.calls) == 3
    assert "另见附件甲" in result(r.model.calls[-1], "reopen")["items"][0]["text"]
    assert "乙文收尾可退款" in result(r.model.calls[-1], "b")["items"][0]["text"]
    assert r.app.status(ROOM, ALICE, rid)["model_calls"] == 3
    assert "租金取消" in deliver(r).text


def test_unfit_continuation_restarts_from_host_observations_without_an_orphaned_tool_result(trial):
    r = trial
    r.app.budget = Budget(window=10000)
    # Force a restart on the full token projection, even with cheap ASCII continuation text.
    opaque = ({"type": "reasoning", "encrypted_content": "never-copy" * 3000},)
    r.web.pages = [ARTICLE]
    r.model.replies = [replace(FETCH, continuation=opaque), "周五看得到"]
    run(r, "读一下 " + LINK)
    final = r.model.calls[-1]["messages"]
    assert len(final) == 1 and final[0]["role"] == "user" and "never-copy" not in str(final)
    view = json.loads(final[0]["content"])
    assert view["previous_observations"][0]["result"]["items"][0]["text"] == ARTICLE.text
    assert "周五" in deliver(r).text and len(r.web.calls) == 1


def test_recovered_page_stays_compactable_and_reopenable_after_backoff(trial):
    r = trial
    r.app.budget = Budget(window=24000)
    first = pair(r)
    r.web.pages.insert(1, replace(ARTICLE, url=OTHER, status="restricted", safe_code="upstream_503"))

    def expand():
        initial = json.loads(r.model.calls[-1]["messages"][0]["content"])
        observed = initial["previous_observations"]
        first, second = (o["result"] for o in observed)
        assert second["attempts"][0]["detail"] == "upstream_503"
        return tools(("lift", "web_fetch", {"target": first["items"][0]["expand_ref"]}))

    r.model.replies = [first, expand, "租金取消。"]
    rid = run(r, REQUEST)
    assert len(r.web.calls) == 2 and not r.app.delivery.claim(ROOM, "test")
    r.app.close()
    r.app = r.reopen()
    r.app.budget = Budget(window=24000)
    r.now[0] += 600
    assert r.app.work_one() == rid and len(r.web.calls) == 3
    assert "中段通知租金" in result(r.model.calls[-1], "lift")["items"][0]["text"]
    assert "租金取消" in deliver(r).text
