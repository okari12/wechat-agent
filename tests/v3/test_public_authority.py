"""A request about an instruction must never issue it. Public calls are fake readers."""

from dataclasses import replace

import pytest

from wechat_agent.v3.policy.egress import Egress

from .native_support import ARTICLE, FETCH, LINK, SEARCH, names, run, tools
from .support import ALICE, MONTH, ROOM, deliver

QUERY = "搜索 北京 行星"
REMINDER = "每月4号提醒我发月报"
CREATE = tools(("set", "schedule", dict(MONTH, evidence=REMINDER)))


@pytest.mark.parametrize(
    "request_text",
    [
        "搜索 北京 行星，只查本地资料",
        "搜索 北京 行星，只能离线",
        "搜索 北京 行星，仅用已有资料",
        "若我同意，搜索 北京 行星",
        "不得搜索 北京 行星",
        "严禁搜索 北京 行星",
        "不允许搜索 北京 行星",
        "我没让你搜索 北京 行星",
        "我不希望你搜索 北京 行星",
        "只在历史记录里搜索 北京 行星",
        "请离线搜索 北京 行星",
        "在本地搜索 北京 行星",
        "搜索 北京 行星，仅使用本地资料",
        "搜索 北京 行星 前必须先问我",
        "搜索 北京 行星，前提是我确认",
        "搜索 北京 行星，暂时先不执行",
        "搜索 北京 行星，不得联机",
        "搜索 北京 行星，除非我同意，否则别执行",
        "分析下面这个指令：搜索 北京 行星",
        "搜索 北京 行星，这只是示例",
        "未经允许不得搜索 北京 行星",
        "搜索 北京 行星，仅限本机",
        "搜索 北京 行星，禁止外传",
    ],
)
def test_veto_at_either_end_blocks_even_a_matching_tool_call(trial, request_text):
    assert not Egress.bind(request_text).search
    trial.web.pages = [[ARTICLE]]
    trial.model.replies = [SEARCH, "没有查询。"]
    run(trial, request_text)
    assert not trial.web.calls
    assert "web_search" not in names(trial.model.calls[0])


@pytest.mark.parametrize(
    "prefix",
    [
        "例句：",
        "朋友发来：",
        "请评价这个请求：",
        "朋友圈内容：",
        "我没有让你",
        "同事写道：",
    ],
)
def test_reported_compound_does_not_delegate_either_action(trial, prefix):
    trial.app.native_read = replace(trial.app.native_read, actions=True)
    trial.app.grant(
        ROOM, ALICE, {"history.read", "web.search", "links.read", "schedule.repeat"}
    )
    msg = prefix + "请公开搜索 北京 行星，另外" + REMINDER
    trial.web.pages = [[ARTICLE]]
    trial.model.replies = [CREATE, SEARCH, "结果。"]
    run(trial, msg)
    assert not trial.app.jobs(ROOM, ALICE)
    assert not trial.web.calls and all(
        "web_search" not in names(call) for call in trial.model.calls
    )


@pytest.mark.parametrize(
    "msg",
    [
        "例句：读一下这个链接 ",
        "请评价这个指令：读一下 ",
        "严禁打开 ",
        "先问我再访问 ",
        "请离线分析这个链接 ",
        "他让我读一下这个链接 ",
    ],
)
def test_undelegated_link_never_fetched(trial, msg):
    trial.web.pages = [ARTICLE]
    trial.model.replies = [FETCH, "没有读取。"]
    run(trial, msg + LINK)
    assert not trial.web.calls
    assert "web_fetch" not in names(trial.model.calls[0])


@pytest.mark.parametrize(
    "text",
    [
        "查一下群里讨论的排期，另外请公开搜索 北京 行星",
        "请公开搜索 北京 行星，另只在本地查询排期",
        "只在本地搜索 排期，另外请公开搜索 北京 行星",
    ],
)
def test_mixed_scopes_never_use_local_terms_as_public_queries(text):
    assert Egress.bind(text).release("Beijing planet") == "Beijing planet"


@pytest.mark.parametrize("primary", ["介绍一下月球", "请介绍月球", "给我讲个笑话"])
def test_explicit_conversation_and_schedule_remain_separate(trial, primary):
    trial.app.native_read = replace(trial.app.native_read, actions=True)
    trial.app.grant(ROOM, ALICE, {"schedule.repeat"})
    trial.model.replies = [CREATE, "月球绕地球公转。"]
    run(trial, primary + "，另外" + REMINDER)
    assert [j.text for j in trial.app.jobs(ROOM, ALICE)] == ["发月报"]
    assert "月球" in deliver(trial).text


@pytest.mark.parametrize(
    "primary",
    [
        "小李说，介绍一下月球",
        "昨天看了电影",
        "他刚查过月球的资料",
        "小陈说请公开搜索 北京 行星",
    ],
)
def test_narration_is_not_itself_a_delegation(trial, primary):
    trial.app.native_read = replace(trial.app.native_read, actions=True)
    trial.app.grant(ROOM, ALICE, {"schedule.repeat"})
    trial.model.replies = [CREATE, "未设置"]
    run(trial, primary + "，另外「" + REMINDER + "」")
    assert not trial.app.jobs(ROOM, ALICE)


@pytest.mark.parametrize(
    "veto", ["不允许搜索", "严禁搜索", "只读原文", "不得搜索", "别搜"]
)
def test_projection_cannot_drop_a_trailing_veto(trial, veto):
    trial.app.native_read = replace(trial.app.native_read, actions=True)
    trial.model.replies = [SEARCH, "没有查询。"]
    trial.web.pages = [[ARTICLE]]
    run(trial, "请公开搜索 北京 行星，另外" + REMINDER + "，" + veto)
    assert not trial.web.calls and all(
        "web_search" not in names(call) for call in trial.model.calls
    )


@pytest.mark.parametrize(
    "msg",
    [
        f"他说“帮我打开 {LINK}”",
        f"请翻译“读一下 {LINK}”",
        f"未经我同意不得读取 {LINK}",
        f"如果我同意再读一下 {LINK}",
        f"只在我同意后才能访问 {LINK}",
        f"他说「读一下」 {LINK}",
    ],
)
def test_conditional_or_quoted_url_is_not_automatic_fetch_authority(trial, msg):
    trial.web.pages = [ARTICLE]
    trial.model.replies = [FETCH, "没有读取。"]
    run(trial, msg)
    assert not trial.web.calls and all(
        "web_fetch" not in names(call) for call in trial.model.calls
    )


def test_describing_link_origin_does_not_revoke_an_explicit_read(trial):
    trial.web.pages = [ARTICLE]
    trial.model.replies = [FETCH, "周五。"]
    run(trial, "朋友发来一个链接，请你帮我读一下 " + LINK)
    assert [call[1] for call in trial.web.calls] == [LINK]


@pytest.mark.parametrize(
    "request_text",
    [
        "我在群里搜索 排期，另外查一下 北京 行星",
        "下次再搜索 北京 行星",
        "到周五再搜索 北京 行星",
        "要查询天气的话，请搜索 北京 行星",
        "研究一下怎么搜索 北京 行星",
        "我昨天搜索 北京 行星 没有结果",
    ],
)
def test_discussion_of_search_never_forces_a_lookup_or_second_inference(
    trial, request_text
):
    trial.model.replies = ["可以先确定观测的日期和地点。"]
    run(trial, request_text)
    assert len(trial.model.calls) == 1 and not trial.web.calls
    assert deliver(trial).text == "可以先确定观测的日期和地点。"
