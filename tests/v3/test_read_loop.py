"""Exercise intake -> real model request shape -> checked commit -> device receipt."""

import pytest

from wechat_agent.v3.app import Message

from . import native_support as sample
from .native_support import names, result, run, tools
from .support import ALICE, ROOM, deliver


def test_protected_data_never_makes_it_to_external_search(trial):
    trial.app.receive(ROOM, Message("secret", "eve", "内部计划", trial.now[0] - 2, author="小何"))
    trial.model.replies = [tools(("a", "web_search", {"query": "内部计划"})), sample.SEARCH, "有结果"]
    trial.web.pages = [[sample.ARTICLE]]
    run(trial, "请公开搜索 北京 行星 观察")
    assert result(trial.model.calls[1], "a")["safe_code"] == "invalid_query"
    assert [c[1] for c in trial.web.calls] == ["行星 北京"]


def test_x01_login_wall_rephrase_in_english_and_verify_article(trial):
    from dataclasses import replace

    r = trial
    notice = replace(
        sample.ARTICLE,
        url="https://observatory.example/notice",
        title="Planet visibility in Beijing",
        text="Only Friday is confirmed.",
    )
    r.web.pages = [sample.WALL, [], [replace(notice, text="See the observatory notice.")], notice]
    r.model.replies = [
        sample.FETCH,
        tools(("empty", "web_search", {"query": "北京 行星 观测"})),
        tools(("en", "web_search", {"query": "Beijing planet visibility Friday observatory"})),
        tools(("notice", "web_fetch", {"target": "hit1"})),
        "未读到指定原文，天文台公告说北京周五可以观测行星。\n[参考来源]",
    ]
    rid = run(r, "原帖打不开就换词查，周五北京能看到行星吗？ " + sample.LINK)
    assert [c[1] for c in r.web.calls] == [sample.LINK, "北京 行星 观测", "Beijing planet visibility Friday observatory", notice.url]
    assert result(r.model.calls[1], "read")["safe_code"] == "access_wall"
    assert result(r.model.calls[2], "empty")["safe_code"] == "empty_result"
    assert result(r.model.calls[3], "en")["items"][0]["coverage"] == "snippet"
    assert result(r.model.calls[4], "notice")["items"][0]["coverage"] == "article"
    assert "登录后可见" not in str(r.model.calls)
    text = deliver(r).text
    assert "未读到指定原文" in text and "周五" in text and notice.url in text
    assert r.app.status(ROOM, ALICE, rid)["delivery"] == ["confirmed"]


def _empty_local():
    return [
        tools(("local1", "recall", {"query": "行星 北京"})),
        tools(("local2", "recall", {"query": "行星"}), ("local3", "recall", {"query": "观测"})),
    ]


@pytest.mark.parametrize("found", [False, True])
def test_two_empty_local_batches_allow_only_a_public_lookup_and_one_refinement(trial, found):
    trial.web.pages = [[], [sample.ARTICLE] if found else []]
    trial.model.replies = [
        *_empty_local(), sample.SEARCH, tools(("refine", "web_search", {"query": "北京 行星 观测"})),
        "周五能看到行星。" if found else "无法核实。",
    ]
    rid = run(trial, "查一下北京行星观测日期")
    assert [c[1] for c in trial.web.calls] == ["行星 北京", "北京 行星 观测"]
    assert [names(c) for c in trial.model.calls[2:4]] == [{"web_search"}] * 2
    assert ("recall" in names(trial.model.calls[-1])) == found
    assert found or not names(trial.model.calls[-1])
    assert ("周五" in deliver(trial).text) == found
    with trial.app.store.read() as db:
        assert db.execute("SELECT tools FROM read_runs WHERE run=?", (rid,)).fetchone()[0] == 5


def test_native_search_as_article_topic_does_not_disable_public_read(trial):
    trial.web.pages = [sample.ARTICLE]
    trial.model.replies = [sample.FETCH, "周五可以观测。"]
    run(trial, "看看这篇介绍内置搜索的文章 " + sample.LINK)
    assert [call[1] for call in trial.web.calls] == [sample.LINK]
    assert "周五" in deliver(trial).text
