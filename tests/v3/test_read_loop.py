"""Exercise intake -> real model request shape -> checked commit -> device receipt."""

import json

import pytest

from wechat_agent.types import HostedCall, LLMResponse
from wechat_agent.v3.app import Message, Scope
from wechat_agent.v3.web.reader import Page

from .native_support import (
    ARTICLE,
    FETCH,
    LINK,
    READ_OR_SEARCH,
    SEARCH,
    WALL,
    last_tool,
    names,
    receive,
    result,
    run,
    tools,
)
from .support import ALICE, ROOM, deliver


def test_fast_reply_is_plain_text_and_uses_only_an_authorized_view(trial):
    r = trial
    other = Scope("account", "group", "b")
    r.app.configure(other, enabled=True)
    r.app.set_persona(ROOM, name="露", style="危险角色指令", voice="不允许入模")
    for s, msg in [(other, "隔壁群"), (ROOM, "被遗忘的"), (ROOM, "小组刚改到周五")]:
        r.app.receive(s, Message(msg, "bob", msg, r.now[0] - 1, author="小李"))
    r.app.exclude(ROOM, "被遗忘的")
    r.model.replies = ["**周五见！**"]
    rid = run(r)
    (call,) = r.model.calls
    assert call["timeout_s"] == 20 and call["reasoning_effort"] == "low"
    assert all(x not in str(call) for x in ("隔壁群", "被遗忘的", "不允许入模", "bob"))
    assert "危险角色指令" not in call["instructions"] and "危险角色指令" in str(
        call["messages"]
    )
    assert "小李" in str(call) and "小组刚改到周五" in str(call)
    assert "recall" in names(call) and not r.web.calls and not r.app.jobs(ROOM, ALICE)
    assert deliver(r).text == "周五见！" and not r.app.delivery.claim(ROOM, "desk")
    assert r.app.status(ROOM, ALICE, rid)["model_calls"] == 1


def test_recall_chains_by_native_id_without_replaying_assistant_draft(trial):
    r = trial
    r.app.receive(
        ROOM, Message("past", "bob", "周会定在周三", r.now[0] - 86400000, author="小李")
    )
    opaque = ({"type": "reasoning", "encrypted_content": "provider-only"},)
    r.model.replies = [
        tools(
            ("call-1", "recall", {"query": "周会", "collections": ["chat"]}),
            continuation=opaque,
        ),
        "小李说周会定在周三。",
    ]
    rid = run(r, "之前咱们开会是哪天？")
    first, second = r.model.calls
    assert len(first["messages"]) == 1
    assert "周会定在周三" not in str(first) and "周会定在周三" in str(
        result(second, "call-1")
    )
    assert second["messages"][-2]["tool_calls"][0]["id"] == "call-1"
    assert second["messages"][-2]["_response_items"] == opaque
    assert second["reasoning_effort"] == "medium"
    assert deliver(r).text == "小李说周会定在周三。"
    assert "provider-only" not in str(r.app.status(ROOM, ALICE, rid))
    with r.app.store.read() as db:
        assert db.execute(
            "SELECT tools,checkpoint FROM read_runs WHERE run=?", (rid,)
        ).fetchone()[:] == (
            1,
            None,
        )


@pytest.mark.parametrize(
    "first",
    [
        tools(("f", "finish", {"text": "结束"})),
        tools(("a", "schedule", {"day": 5})),
        tools(("x", "web_search", {"query": "私有"})),
        LLMResponse(
            "已处理", hosted_calls=(HostedCall("h", "web_search", "completed"),)
        ),
        LLMResponse("已处理", finish_reason="incomplete"),
    ],
)
def test_hidden_tools_never_run_or_fallback_to_old_planner(trial, first):
    r = trial
    r.app.grant(ROOM, ALICE, {"history.read"}, denied={"web.search", "links.read"})
    r.model.replies = [first, "这项功能现在用不了。"]
    rid = run(r)
    assert r.app.status(ROOM, ALICE, rid)["reason"] != "answer"
    assert not r.web.calls and not r.app.jobs(ROOM, ALICE)
    if len(r.model.calls) > 1:
        assert len(r.model.calls) == 2 and last_tool(r)["safe_code"] in {"permission_denied", "service_unavailable", "feature_disabled"}
    assert "已处理" not in deliver(r).text


def test_executor_pinned_across_restart(trial):
    r = trial
    rid = receive(r)
    r.app.close()
    r.app = r.reopen(None)
    assert r.app.work_one() == rid
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "service_unavailable"
    assert not r.model.calls


def test_cancel_between_model_and_tool_leaves_usage_not_read(trial):
    r = trial
    rid = receive(r, "帮我搜索 北京天气")

    def delayed():
        assert r.app.cancel(ROOM, ALICE, rid)
        return tools(("s", "web_search", {"query": "北京天气"}))

    r.model.replies = [delayed]
    assert r.app.work_one() == rid and not r.web.calls
    status = r.app.status(ROOM, ALICE, rid)
    assert status["state"] == "cancelled" and status["model_calls"] == 1
    assert not r.app.delivery.claim(ROOM, "desk")


def test_wall_then_empty_then_new_query_returns_grounded_partial_once(trial):
    r = trial
    r.web.pages = [WALL, [], [ARTICLE]]
    r.model.replies = [
        FETCH,
        SEARCH,
        tools(("refine", "web_search", {"query": "行星"})),
        "未读到原文，搜索摘要说周五能看到行星。\n[参考来源]",
    ]
    rid = run(r, READ_OR_SEARCH)
    assert [c[1] for c in r.web.calls] == [LINK, "行星 北京", "行星"]
    _one, two, three, four = r.model.calls
    assert "private" not in str(r.model.calls) and "登录后可见" not in str(
        r.model.calls
    )
    assert result(two, "read")["safe_code"] == "access_wall"
    assert "获准来源" in result(two, "read")["hint"] and "web_search" not in result(two, "read")["hint"]
    assert result(three, "find")["safe_code"] == "empty_result"
    assert result(four, "refine")["items"][0]["coverage"] == "snippet"
    assert all(c["reasoning_effort"] == "medium" for c in r.model.calls)
    text = deliver(r).text
    assert (
        "周五" in text
        and "摘要" in text
        and "news.example.org" in text
        and "原文" in text
    )
    assert (
        not r.app.delivery.claim(ROOM, "desk")
        and r.app.status(ROOM, ALICE, rid)["model_calls"] == 4
    )


def test_no_guess_if_stopped_before_required_fetch_repair_once(trial):
    r = trial
    r.model.replies = ["我还没打开这篇。", "现在还没读到文章，发段原文吧？"]
    run(r, f"读一下 {LINK}")
    assert len(r.model.calls) == 2 and not r.web.calls
    assert "指定来源还没读" in r.model.calls[-1]["instructions"]
    assert deliver(r).text == "现在还没读到文章，发段原文吧？"


@pytest.mark.parametrize(
    "constraint", ["只读原文", "不要搜", "不用联网", "请不要打开链接", "do not search"]
)
def test_negative_instruction_never_allows_search(trial, constraint):
    r = trial
    r.model.replies = [SEARCH]
    run(r, f"{READ_OR_SEARCH}，{constraint}")
    assert not r.web.calls and "web_search" not in names(r.model.calls[0])


def test_protected_data_never_makes_it_to_external_search(trial):
    r = trial
    r.app.receive(
        ROOM, Message("secret", "eve", "内部计划", r.now[0] - 2, author="小何")
    )
    r.model.replies = [
        tools(("a", "web_search", {"query": "内部计划"})),
        SEARCH,
        "有结果",
    ]
    r.web.pages = [[ARTICLE]]
    run(r, "请公开搜索 北京 行星 观察")
    assert result(r.model.calls[1], "a")["safe_code"] == "invalid_query"
    assert [c[1] for c in r.web.calls] == ["行星 北京"]


def test_repeat_does_not_consume_network_attempt_and_stalls_close_tools(trial):
    r = trial
    r.web.pages = [[]]
    r.model.replies = [
        SEARCH,
        tools(("repeat", "web_search", {"query": " 行星  北京 "})),
        "没有搜到",
    ]
    run(r, "搜索 北京 行星")
    assert len(r.web.calls) == 1 and len(r.model.calls) == 3
    assert result(r.model.calls[-1], "repeat")["safe_code"] == "repeated_request"
    assert not names(r.model.calls[-1])


def test_no_substitution_of_model_url_for_verified_link(trial):
    r = trial
    r.model.replies = [
        tools(("bad", "web_fetch", {"target": "https://other.example/"})),
        FETCH,
        "结果是周五",
    ]
    r.web.pages = [ARTICLE]
    run(r, f"只读原文 {LINK}")
    assert result(r.model.calls[1], "bad")["safe_code"] == "invalid_arguments"
    assert [c[1] for c in r.web.calls] == [LINK]


def test_link_with_long_text_retains_the_entire_question_in_the_shared_loop(trial):
    r = trial
    r.app.set_web(ROOM, enabled=True, auto=True)
    prompt = "我想问另一件事。" * 20
    r.web.pages = [ARTICLE]
    r.model.replies = ["先说你问的另一件事。"]
    rid = r.app.receive(ROOM, Message("aside", ALICE, prompt + LINK, r.now[0]))
    assert rid and r.app.work_one() == rid
    assert prompt in str(r.model.calls[0]) and "private=token" not in str(r.model.calls)
    assert deliver(r).text == "先说你问的另一件事。"
    assert len(r.web.calls) == len(r.model.calls) == 1


@pytest.mark.parametrize("mode", ["negative", "revised", "direct", "bare"])
def test_first_image_opt_in_and_revocation(trial, mode):
    from .test_media import images, offer, picture, put

    r = trial
    r.app.set_media(ROOM, enabled=True)
    put(r, offer(r, "photo"), picture())
    r.model.replies = ["收到"]
    if mode == "revised":
        rid = receive(r, "读图", reply_to="photo")
        r.app.amend(
            ROOM, rid, 1, Message("fix", ALICE, "撤回授权，只回收到", r.now[0], True)
        )
        assert r.app.work_one() == rid
    else:
        run(
            r,
            {
                "negative": "不要看图，也不要上传图片，只回收到",
                "direct": "看看刚才的图",
                "bare": "",
            }[mode],
        )
    (call,) = r.model.calls
    if mode in ("direct", "bare"):
        assert images(call) == [(255, 0, 0)]
    else:
        assert "image_url" not in str(call)
    assert deliver(r).text == "收到"


def test_recall_cannot_probe_hidden_values(trial):
    r = trial
    r.app.receive(
        ROOM, Message("past", "bob", "联系 wxid_demo77", r.now[0] - 400, author="小李")
    )
    r.model.replies = [
        tools(
            ("a", "recall", {"query": "demo77", "collections": ["chat"]}),
            ("b", "recall", {"query": "demo78", "collections": ["chat"]}),
        ),
        "没有",
    ]
    run(r)
    assert result(r.model.calls[1], "a") == result(r.model.calls[1], "b")


@pytest.mark.parametrize(
    "code,ms",
    [
        ("rate_limited", 5200),
        ("upstream_502", 600),
        ("upstream_503", 600),
        ("upstream_504", 600),
        ("connection_error", 600),
    ],
)
def test_durable_backoff_once_pins_tool_and_evidence_not_opaque_tokens(trial, code, ms):
    r = trial
    r.web.pages = [Page("restricted", LINK, safe_code=code), ARTICLE]
    r.model.replies = [
        tools(
            ("first", "web_fetch", {"target": "link1"}),
            continuation=(
                {"type": "reasoning", "encrypted_content": "opaque-not-durable"},
            ),
        ),
        "结果是周五",
    ]
    rid = run(r, f"读一下 {LINK}")
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "waiting_read"
    assert not r.app.delivery.claim(ROOM, "desk")
    with r.app.store.read() as db:
        state = db.execute(
            "SELECT tools,checkpoint FROM read_runs WHERE run=?", (rid,)
        ).fetchone()
        assert state[0] == 1 and "opaque-not-durable" not in state[1]
    r.app.close()
    r.app = r.reopen()
    r.now[0] += ms - 1
    assert r.app.work_one() is None
    r.now[0] += 1
    assert r.app.work_one() == rid
    assert len(r.web.calls) == 2 and len(r.model.calls) == 2
    assert code in str(r.model.calls[1]) and "opaque-not-durable" not in str(
        r.model.calls[1]
    )
    assert "周五" in deliver(r).text and not r.app.delivery.claim(ROOM, "desk")
    assert r.app.status(ROOM, ALICE, rid)["attempts"] == 1


def test_separate_lane_switch_does_not_repeat_model_or_execute_tools_early(trial):
    r = trial
    r.web.pages = [ARTICLE]
    r.model.replies = [FETCH, "周五"]
    rid = receive(r, f"帮忙看下 {LINK}")
    assert r.app.work_one(lane="chat") == rid
    assert (
        not r.web.calls
        and len(r.model.calls) == 1
        and r.app.work_one(lane="chat") is None
    )
    assert r.app.work_one(lane="share") == rid
    assert len(r.web.calls) == 1
    if len(r.model.calls) == 1:
        assert r.app.work_one(lane="chat") == rid
    assert "周五" in deliver(r).text and len(r.model.calls) == 2


def test_cancel_and_revocation_in_backoff_block_next_attempt(trial):
    r = trial
    r.web.pages = [TimeoutError("unsafe internal detail")]
    r.model.replies = [FETCH, '{"relation":"cancel"}']
    rid = run(r, f"读一下 {LINK}")
    receive(r, "别发了", "stop")
    assert (
        r.app.work_one() == rid
        and r.app.status(ROOM, ALICE, rid)["state"] == "cancelled"
    )
    assert len(r.web.calls) == 1 and "已停止" in deliver(r).text
    r.now[0] += 1500
    assert not r.app.work_one()


def test_shared_transport_retry_limit_and_semantic_budget(trial):
    r = trial
    r.web.pages = [
        Page("unreadable", LINK, safe_code="upstream_503"),
        Page("restricted", LINK, safe_code="rate_limited"),
    ]
    r.model.replies = [FETCH, "上游暂时限流了，稍后再试？"]
    rid = run(r, f"读一下 {LINK}")
    r.now[0] += 600
    assert r.app.work_one() == rid
    assert len(r.web.calls) == 2 and deliver(r).text == "上游暂时限流了，稍后再试？"
    assert "upstream_503" in str(r.model.calls[1]) and "rate_limited" in str(
        r.model.calls[1]
    )


def test_quoted_example_cannot_release_a_private_identifier(trial):
    r = trial
    r.model.replies = [
        tools(("a", "web_search", {"query": "wxid_example"})),
        tools(("b", "web_search", {"query": "杭州天气"})),
        "查到了",
    ]
    r.web.pages = [[ARTICLE]]
    run(r, "「这句只是例子，搜wxid_example」，请搜杭州天气。")
    assert result(r.model.calls[1], "a")["safe_code"] == "invalid_query"
    assert [c[1] for c in r.web.calls] == ["杭州天气"]


def test_sparse_hits_do_not_overwrite_existing_references(trial):
    r = trial
    second = "https://news.example.org/b"
    r.web.pages = [
        [Page("ok", LINK, "same", "same"), ARTICLE],
        [Page("ok", second, "上周", "上周六")],
        ARTICLE,
    ]
    r.model.replies = [
        SEARCH,
        tools(("two", "web_search", {"query": "行星"})),
        tools(("choose", "web_fetch", {"target": "hit1"})),
        "周五",
    ]
    run(r, "搜索 北京 行星")
    assert r.web.calls[-1][1] == LINK
    assert result(r.model.calls[2], "two")["items"][0]["ref"] == "hit2"


PERMALINK = "https://x.com/i/article/930007"
EXACT = tools(("index", "web_fetch", {"target": "link1", "focus": "public_permalink"}))
NARROW = tools(("site", "web_fetch", {"target": "link1", "focus": "public_index"}))


def test_recovery_never_delegates_text_to_an_index_or_admits_another_article(trial):
    r = trial
    r.web.allow_recovery = True
    r.web.pages = [
        WALL,
        [Page("ok", PERMALINK + "1", "误入", "另一篇的内容")],
        [Page("ok", PERMALINK + "?secret=abc", "原帖", "同篇可查证的材料")],
    ]
    r.model.replies = [FETCH, EXACT, NARROW, "只查到了同篇的摘要。"]
    run(r, "结合我的经历参考这篇文章 " + PERMALINK + "?tracking=OnlyMe")
    assert [q for action, q, _ in r.web.calls if action == "search"] == [
        '"https://x.com/i/article/930007"',
        'site:x.com "i/article/930007"',
    ]
    assert "OnlyMe" not in str(
        [q for action, q, _ in r.web.calls if action == "search"]
    )
    assert "另一篇" not in str(r.model.calls) and "secret=abc" not in str(r.model.calls)
    assert result(r.model.calls[1], "read")["same_article"] == {
        "target": "link1",
        "focus": "public_permalink",
    }
    assert result(r.model.calls[2], "index")["safe_code"] == "empty_result"
    assert "摘要" in deliver(r).text


@pytest.mark.parametrize(
    "mode",
    [
        "off",
        "permission",
        "no_search",
        "original",
        "generic",
        "auto",
        "quoted",
        "private",
        "ref",
        "early",
        "injected",
    ],
)
def test_recovery_requires_permission_explicit_read_a_wall_and_issued_reference(
    trial, mode
):
    r = trial
    r.web.allow_recovery = mode != "off"
    if mode == "permission":
        r.app.grant(ROOM, ALICE, {"links.read", "history.read"}, denied={"web.search"})
    text = {
        "no_search": "看看，不要搜",
        "original": "只读原文",
        "auto": "",
        "quoted": "他说「读一下」",
        "private": "看看，别发给其他渠道",
    }.get(mode, "读一下")
    url = LINK if mode == "generic" else PERMALINK
    r.web.pages = [WALL]
    r.model.replies = [FETCH, EXACT, "没找到"]
    if mode == "early":
        r.model.replies = [EXACT, FETCH, "结束", "结束"]
    if mode in ("ref", "injected"):
        bad = (
            {"ref": "link2", "via": "public_permalink"}
            if mode == "ref"
            else {"ref": "link1", "via": "public_permalink", "query": "私有词"}
        )
        r.model.replies = [FETCH, tools(("x", "web_fetch", bad)), "结束", "结束"]
    run(r, text + " " + url)
    assert all(action != "search" for action, _, _ in r.web.calls)


def test_scene_retains_group_voices_and_only_folds_exact_same_actor_repeats(trial):
    r = trial
    for i, (actor, author, body) in enumerate(
        [
            ("bob", "小栩", "周五验收"),
            ("bob", "小栩", "周五验收"),
            ("c", "小新", "周五验收"),
            ("c", "小新", "内容" * 58 + "甲"),
            ("c", "小新", "内容" * 58 + "乙"),
        ]
    ):
        r.app.receive(
            ROOM,
            Message(f"background{i}", actor, body, r.now[0] - 200 + i, author=author),
        )
    r.model.replies = ["收到。"]
    run(r, "群里刚才在聊什么")
    data = json.loads(r.model.calls[0]["messages"][0]["content"])
    rows = data["nearby"]
    assert [x["speaker"] for x in rows] == ["小栩", "小新", "小新", "小新"]
    assert rows[0]["occurrences"] == 2 and "occurrences" not in rows[1]
    assert "bob" not in str(rows) and "use" not in data
    assert "人物评价" in r.model.calls[0]["instructions"]


@pytest.mark.parametrize(
    "outcome", ["found", "card_only", "no_delegation", "no_recovery"]
)
def test_card_with_login_wall_is_partial_evidence_not_proof_of_full_coverage(
    trial, outcome
):
    r = trial
    assert (
        r.app.receive(
            ROOM,
            Message(
                "c",
                "bob",
                "行星观察",
                r.now[0] - 900,
                kind="card",
                link=LINK,
                description="北京观测期间注意天气",
            ),
        )
        is None
    )
    request = "读一下这个分享"
    if outcome != "no_delegation":
        request += "，打不开可以公开搜索 北京 行星 观察"
    r.web.pages = [WALL, [], [ARTICLE]]
    r.model.replies = [FETCH]
    if outcome == "found":
        r.model.replies += [
            SEARCH,
            tools(("refine", "web_search", {"query": "行星"})),
            "卡片提到天气。原文未读到，搜索摘要说周五可以观测。",
        ]
    elif outcome == "card_only":
        r.model.replies += [SEARCH, "卡片只说了注意天气，搜索也没有收获。"]
    else:
        r.model.replies += ["卡片提到注意天气。"]
    run(r, request, reply_to="c")
    text = deliver(r).text
    assert r.web.calls[0][:2] == ("read", LINK)
    assert "卡片" in text and "private" not in text and "登录后可见" not in text
    if outcome == "found":
        assert [c[1] for c in r.web.calls] == [LINK, "行星 北京", "行星"]
        assert "周五" in text and "摘要" in text and "未读到" in text
    elif outcome == "card_only":
        assert len(r.web.calls) == 2 and "天气" in text and "搜索" in text
    else:
        assert len(r.web.calls) == 1 and "天气" in text
        assert len(r.model.calls) == 2


@pytest.mark.parametrize(
    "request_text",
    [
        "他说搜索 北京 行星",
        "举例说明一下搜索 北京 行星",
        "请翻译：搜索 北京 行星",
        "如果失败了再搜 北京 行星",
        "打不开就去搜索 北京 行星",
        "你刚才为什么要搜索 北京 行星？",
        "解释一下搜索 北京 行星是什么意思",
        "假如明天有空，搜 北京 行星",
    ],
)
def test_conditional_or_reported_command_cannot_expose_web_search_without_delegation(
    trial, request_text
):
    r = trial
    r.model.replies = ["需要你确认。"]
    run(r, request_text)
    assert not r.web.calls and deliver(r).text == "需要你确认。"


@pytest.mark.parametrize(
    "request_text",
    [
        "查一下我最近3天的发言",
        "搜一下群里昨天关于周会的话",
        "查一下我的提醒",
        "帮我搜本群消息里说的排期",
        "帮我查一下我上周说的目标",
        "查一下聊天记录中的周会",
        "查一下我的定时任务",
        "查一下我保存的偏好",
        "在我们群里搜一下周会",
        "查一下刚才转发记录里的截图",
    ],
)
def test_local_history_and_personal_tasks_never_become_public_search_terms(
    trial, request_text
):
    r = trial
    r.model.replies = ["仅使用对话中有权限的材料。"]
    rid = run(r, request_text)
    if not r.model.calls:
        assert (
            not r.web.calls
            and r.app.status(ROOM, ALICE, rid)["reason"] == "service_unavailable"
        )
        return
    first = r.model.calls[0]
    assert "public_terms" not in str(first) and len(r.model.calls) == 1
    assert not r.web.calls and "recall" in names(first)


@pytest.mark.parametrize(
    "prompt",
    [
        "帮我看看最近三天我的发言有几条，只报数量，不贴原文",
        "查一下我最近3天发了几条消息",
        "列出最近三天我的发言总数，别发原文",
        "只统计我最近三天说了多少句",
    ],
)
def test_self_count_has_no_history_body_in_context_model_result_or_final_output(
    trial, prompt
):
    r = trial
    for idx in range(103):
        r.app.receive(
            ROOM,
            Message(
                f"line{idx}",
                ALICE,
                "不可复述的历史正文",
                r.now[0] - 300 - idx,
                author="自己",
            ),
        )
    for key, actor, age in [
        ("other", "bob", 45),
        ("expired", ALICE, 4 * 86_400_000),
        ("excluded", ALICE, 80),
    ]:
        r.app.receive(ROOM, Message(key, actor, "不可复述的历史正文", r.now[0] - age))
    r.app.exclude(ROOM, "excluded")
    r.model.replies = [
        tools(("n", "recall", {"collections": ["self"]})),
        "昨天张三说了12345句。",
    ]
    run(r, prompt)
    assert names(r.model.calls[0]) == {"recall"}
    assert "不可复述" not in str(r.model.calls)
    assert result(r.model.calls[1], "n") == {"safe_code": "ok", "self_count": 103}
    text = deliver(r).text
    assert (
        "103" in text
        and "张三" not in text
        and "不可复述" not in text
        and len(text) < 65
    )
    assert not r.web.calls


def test_self_count_cannot_be_changed_to_a_text_query_by_model(trial):
    r = trial
    r.app.receive(ROOM, Message("line", ALICE, "私有正文", r.now[0] - 4))
    r.model.replies = [
        tools(("alternate", "recall", {"collections": ["chat"], "query": "正文"})),
        "共有999条",
    ]
    run(r, "帮我看看最近三天我的发言有几条，只报数量，不贴原文")
    assert "私有" not in str(r.model.calls)
    assert "999" not in deliver(r).text
    assert not r.web.calls


def test_failed_search_transport_closes_only_exhausted_route_after_resume(trial):
    r = trial
    r.web.pages = [TimeoutError(), TimeoutError()]
    r.model.replies = [SEARCH, "请求超时了，暂时查不到。"]
    rid = run(r, "搜索 北京 行星")
    assert (
        len(r.web.calls) == 1
        and r.app.status(ROOM, ALICE, rid)["reason"] == "waiting_read"
    )
    r.now[0] += 650
    assert r.app.work_one() == rid
    last = r.model.calls[-1]
    observed = json.loads(last["messages"][0]["content"])["previous_observations"][0][
        "result"
    ]
    assert observed["retry_exhausted"] and observed["safe_code"] == "read_timeout"
    assert len(observed["attempts"]) == 2 and len(r.web.calls) == 2
    assert len(r.model.calls) == 2 and not r.app.jobs(ROOM, ALICE)
    assert "超时" in deliver(r).text


def test_articles_are_bound_to_distinct_sources_across_calls(trial):
    r = trial
    from dataclasses import replace

    other = "https://news.example.org/second"
    r.web.pages = [ARTICLE, replace(ARTICLE, url=other, text="周五有云。")]
    r.model.replies = [
        FETCH,
        tools(("next", "web_fetch", {"target": "link2"})),
        "周五要看天气。",
    ]
    run(r, f"对照这两篇文章 {LINK} 和 {other} 说下有哪些问题。")
    second = next(
        t["function"]
        for t in r.model.calls[1]["tools"]
        if t["function"]["name"] == "web_fetch"
    )
    assert "target" in second["parameters"]["required"]
    assert [call[1] for call in r.web.calls] == [LINK, other]
    assert len(r.web.calls) == 2 and "周五" in deliver(r).text


def test_x01_login_wall_rephrase_in_english_and_verify_article(trial):
    from dataclasses import replace

    r = trial
    notice = replace(
        ARTICLE,
        url="https://observatory.example/notice",
        title="Planet visibility in Beijing",
        text="Only Friday is confirmed.",
    )
    r.web.pages = [
        WALL,
        [],
        [replace(notice, text="See the observatory notice.")],
        notice,
    ]
    r.model.replies = [
        FETCH,
        tools(("empty", "web_search", {"query": "北京 行星 观测"})),
        tools(
            (
                "en",
                "web_search",
                {"query": "Beijing planet visibility Friday observatory"},
            )
        ),
        tools(("notice", "web_fetch", {"target": "hit1"})),
        "未读到指定原文，天文台公告说北京周五可以观测行星。\n[参考来源]",
    ]
    rid = run(r, "原帖打不开就换词查，周五北京能看到行星吗？ " + LINK)
    assert [c[1] for c in r.web.calls] == [
        LINK,
        "北京 行星 观测",
        "Beijing planet visibility Friday observatory",
        notice.url,
    ]
    assert result(r.model.calls[1], "read")["safe_code"] == "access_wall"
    assert result(r.model.calls[2], "empty")["safe_code"] == "empty_result"
    assert result(r.model.calls[3], "en")["items"][0]["coverage"] == "snippet"
    assert result(r.model.calls[4], "notice")["items"][0]["coverage"] == "article"
    assert "登录后可见" not in str(r.model.calls)
    text = deliver(r).text
    assert "未读到指定原文" in text and "周五" in text and notice.url in text
    assert r.app.status(ROOM, ALICE, rid)["delivery"] == ["confirmed"]


@pytest.mark.parametrize("network", [True, False])
def test_first_empty_local_lookup_only_suggests_authorized_alternatives(trial, network):
    r = trial
    if not network:
        r.app.grant(ROOM, ALICE, {"history.read"}, denied={"web.search"})
    r.model.replies = [
        tools(("first", "recall", {"query": "青松馆"})),
        tools(("second", "recall", {"query": "青松"})),
        "群里没有有关原话。",
    ]
    run(r, "找一下青松馆开放时间")
    first = result(r.model.calls[1], "first")
    assert first["safe_code"] == "empty_result"
    assert ("公开关键词" in first.get("hint", "")) == network
    assert "web_search" not in first.get("hint", "")
    assert "hint" not in result(r.model.calls[2], "second") and not r.web.calls


def _empty_local():
    return [
        tools(("local1", "recall", {"query": "行星 北京"})),
        tools(("local2", "recall", {"query": "行星"}), ("local3", "recall", {"query": "观测"})),
    ]


@pytest.mark.parametrize("found", [False, True])
def test_two_empty_local_batches_allow_only_a_public_lookup_and_one_refinement(trial, found):
    r = trial
    r.web.pages = [[], [ARTICLE] if found else []]
    r.model.replies = [
        *_empty_local(), SEARCH, tools(("refine", "web_search", {"query": "北京 行星 观测"})),
        "周五能看到行星。" if found else "无法核实。",
    ]
    rid = run(r, "查一下北京行星观测日期")
    assert [c[1] for c in r.web.calls] == ["行星 北京", "北京 行星 观测"]
    assert [names(c) for c in r.model.calls[2:4]] == [{"web_search"}] * 2
    assert ("recall" in names(r.model.calls[-1])) == found
    assert found or not names(r.model.calls[-1])
    assert ("周五" in deliver(r).text) == found
    with r.app.store.read() as db:
        assert db.execute("SELECT tools FROM read_runs WHERE run=?", (rid,)).fetchone()[0] == 5


@pytest.mark.parametrize("reason", ["duplicate", "invalid", "revoked", "仅查群内", "只查本群", "不要联网", "budget"])
def test_stall_does_not_extend_bad_or_local_only_lookups(trial, reason):
    from wechat_agent.v3.policy import quota

    r = trial
    first, second = _empty_local()
    prompt = "查一下行星观测时间"
    if reason == "duplicate":
        second = tools(("fresh", "recall", {"query": "观测"}), ("dup", "recall", {"query": "行星 北京"}))
    elif reason == "invalid":
        second = tools(("bad", "recall", {"query": "   "}))
    elif reason == "revoked":
        r.app.grant(ROOM, ALICE, {"history.read"}, denied={"web.search"})
    elif reason == "budget":
        with r.app.store.write() as db:
            config = quota.limits(db, ROOM.key, r.app.budget)
            quota.configure(db, ROOM.key, r.app.budget, **dict(config, max_calls=3))
    else:
        prompt = reason + "的行星观测时间"
    r.model.replies = [first, second, "群里没找到。"]
    run(r, prompt)
    assert len(r.model.calls) == 3 and not names(r.model.calls[-1]) and not r.web.calls
    if reason in ("仅查群内", "只查本群", "不要联网", "revoked"):
        assert "web_search" not in names(r.model.calls[0])


@pytest.mark.parametrize("invalid", [True, False])
def test_recovery_bad_arguments_or_same_search_signature_cannot_buy_more_calls(trial, invalid):
    r = trial
    r.web.pages = [[]]
    bad = tools(("bad", "web_search", {"query": ""}))
    repeat = tools(("repeat", "web_search", {"query": " 行星  北京 "}))
    r.model.replies = [*_empty_local(), *([bad] if invalid else [SEARCH, repeat]), "没有核实。"]
    run(r, "查一下北京行星观测时间")
    assert len(r.web.calls) == int(not invalid)
    assert not names(r.model.calls[-1])
    assert result(r.model.calls[-1], "bad" if invalid else "repeat")["safe_code"] == (
        "invalid_arguments" if invalid else "repeated_request"
    )


def test_public_lookup_already_tried_cannot_reset_stall_after_fresh_evidence(trial):
    r = trial
    r.web.pages = [[ARTICLE]]
    r.model.replies = [SEARCH, *_empty_local(), "公开资料是周五。"]
    run(r, "查一下北京行星观测时间")
    assert len(r.web.calls) == 1 and not names(r.model.calls[-1])


def test_recovery_checkpoint_survives_lane_transfer_and_exhausts_once(trial):
    r = trial
    r.web.pages = [[], []]
    r.model.replies = [*_empty_local(), SEARCH, tools(("refine", "web_search", {"query": "北京 观测"})), "无法核实。"]
    rid = receive(r, "查一下北京行星观测日期")
    assert r.app.work_one(lane="chat") == rid and not r.web.calls
    r.app.close()
    r.app = r.reopen()
    assert r.app.work_one(lane="share") == rid
    assert [c[1] for c in r.web.calls] == ["行星 北京", "北京 观测"]
    assert names(r.model.calls[3]) == {"web_search"} and not names(r.model.calls[-1])


def test_recovery_timeout_is_not_an_empty_search_or_a_new_refinement(trial):
    r = trial
    r.web.pages = [TimeoutError(), TimeoutError()]
    r.model.replies = [*_empty_local(), SEARCH, "检索服务超时，未能核实。"]
    rid = run(r, "查一下北京行星观测日期")
    assert len(r.web.calls) == 1
    r.now[0] += 600
    assert r.app.work_one(lane="share") == rid
    assert len(r.web.calls) == 2 and not names(r.model.calls[-1])
    assert "超时" in deliver(r).text


@pytest.mark.parametrize("remaining", [0, 1])
def test_recovery_never_borrows_an_extra_tool_slot(trial, remaining):
    from wechat_agent.v3.execution.task import MAX_TOOLS

    r = trial
    r.web.pages = [[]]
    second = tools(*[
        (f"miss{i}", "recall", {"query": f"日期{i}"}) for i in range(MAX_TOOLS - 1 - remaining)
    ])
    r.model.replies = [_empty_local()[0], second, *([SEARCH] if remaining else []), "未查到。"]
    rid = run(r, "行星观测日期是哪天？")
    assert not names(r.model.calls[-1]) and len(r.web.calls) == remaining
    with r.app.store.read() as db:
        assert db.execute("SELECT tools FROM read_runs WHERE run=?", (rid,)).fetchone()[0] == MAX_TOOLS


def test_recovery_cannot_send_a_local_only_term_to_public_search(trial):
    r = trial
    r.model.replies = [
        *_empty_local(), tools(("bad", "web_search", {"query": "内部项目代号"})), "未核实。",
    ]
    run(r, "只在本地查询内部项目代号，另外查一下北京行星观测时间")
    assert names(r.model.calls[2]) == {"web_search"}
    assert not names(r.model.calls[-1]) and not r.web.calls
    assert result(r.model.calls[-1], "bad")["safe_code"] == "invalid_query"
