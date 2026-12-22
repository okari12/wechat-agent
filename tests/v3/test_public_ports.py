"""All credentialed ports use a synthetic transport. No service account is required."""

import json

import httpx
import pytest

from wechat_agent.v3.sites.services import Sources, Tavily, XPublic, route

from .native_support import FETCH, names, result, run, tools
from .support import ALICE, ROOM, deliver

USER = {"id": "123", "username": "alice", "protected": False}
HOME = "https://mobile.x.com/alice/media?a=tracking&ref_src=trash"
STATUS = "https://x.com/alice/status/234?s=tracking"
TOKEN = "not-a-real-token"


def feed(n="234", text="活动在周五", token="", user=None):
    u = user or USER
    return {
        "data": [
            {
                "id": n,
                "author_id": u["id"],
                "text": text,
                "possibly_sensitive": True,
                "attachments": {"media_keys": ["ordered-second", "ordered-first"]},
            }
        ],
        "meta": {"next_token": token},
        "includes": {
            "users": [u],
            "media": [
                {
                    "media_key": "ordered-first",
                    "type": "photo",
                    "url": "https://pbs.twimg.com/media/alpha.jpg",
                },
                {
                    "media_key": "ordered-second",
                    "type": "photo",
                    "url": "https://pbs.twimg.com/media/beta.jpg",
                },
            ],
        },
    }


def provider(r, values, cap=8, cls=XPublic):
    calls = []

    def respond(request):
        calls.append(request)
        response = values.pop(0)
        if isinstance(response, Exception):
            raise response
        return response if isinstance(response, httpx.Response) else httpx.Response(200, json=response)

    service = cls(TOKEN, daily=cap, per_scope=cap, transport=httpx.MockTransport(respond))
    r.web.ports = Sources(**{"x" if cls == XPublic else "tavily": service})
    return calls


def test_post_binds_id_keeps_article_and_exact_order_drops_tracking(trial):
    r = trial
    payload = feed()
    payload["data"][0].update(article={"title": "专题", "plain_text": "活动在周五举行，正文"})
    calls = provider(r, [payload])
    r.model.replies = [FETCH, "周五举行"]
    run(r, "读一读 " + STATUS)
    assert str(calls[0].url).startswith("https://api.x.com/2/tweets/234?")
    assert "tracking" not in str(calls[0].url)
    assert "正文" in str(r.model.calls[1]) and "周五" in deliver(r).text
    assert TOKEN not in str(r.model.calls)
    assert len(calls) == 1 and not r.web.calls
    assert route(HOME).operation == "timeline"
    assert route("https://x.com/i/article/234") is None


@pytest.mark.parametrize("value", [feed("999"), feed(user=dict(USER, protected=True))])
def test_wrong_or_protected_post_is_not_available_to_model(trial, value):
    r = trial
    calls = provider(r, [value])
    r.model.replies = [FETCH, "这条我读不到。"]
    run(r, "读一下 " + STATUS)
    assert len(calls) == 1 and "我看到了" not in deliver(r).text
    assert not result(r.model.calls[-1],"read").get("items")
    assert "周五" not in str(r.model.calls)


def test_timeline_follows_stable_account_one_cursor_at_a_time(trial):
    r = trial
    calls = provider(
        r, [{"data": USER}, feed(token="server-cursor"), feed("444", "又发了一条", token="server-cursor")]
    )

    def next_page():
        cursor = result(r.model.calls[1], "read")["cursor"]
        return tools(("next", "web_fetch", {"target": "link1", "cursor": cursor}))

    r.model.replies = [FETCH, next_page, "两条"]
    rid = run(r, "读一下这个账号最近的帖子 " + HOME)
    assert [c.url.path for c in calls] == [
        "/2/users/by/username/alice",
        "/2/users/123/tweets",
        "/2/users/123/tweets",
    ]
    assert calls[-1].url.params["pagination_token"] == "server-cursor"
    assert "server-cursor" not in str(r.model.calls) and "cursor" not in result(r.model.calls[2], "next")
    assert "又发了一条" in str(r.model.calls[2])
    with r.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM read_cursors").fetchone()
        assert db.execute("SELECT count(*) FROM external_attempts WHERE run=?", (rid,)).fetchone()[0] == 3
        assert all("alice" not in str(tuple(row)) for row in db.execute("SELECT * FROM external_attempts"))


def test_cursor_does_not_authorize_different_account(trial):
    r = trial
    calls = provider(r, [{"data": USER}, feed(token="server")])

    def cross():
        return tools(
            ("wrong", "web_fetch", {"target": "link2", "cursor": result(r.model.calls[1], "read")["cursor"]})
        )

    r.model.replies = [FETCH, cross, "只核实了第一条"]
    run(r, "分别读两个账号最近的帖子 " + HOME + " https://x.com/other/media")
    assert len(calls) == 2 and result(r.model.calls[2], "wrong")["safe_code"] == "invalid_arguments"


def test_external_daily_budget_includes_account_resolution(trial):
    r = trial
    calls = provider(r, [{"data": USER}], cap=1)
    r.model.replies = [FETCH, "当前超过限额了。"]
    run(r, "读一下这个账号最新推文 " + HOME)
    assert len(calls) == 1 and not result(r.model.calls[-1],"read").get("items")
    assert "成功" not in deliver(r).text


@pytest.mark.parametrize(
    "value,code",
    [
        (httpx.ReadTimeout("private"), "result_unknown"),
        (httpx.Response(403), "permission_denied"),
        (httpx.Response(302, headers={"location": "https://example.org"}), "service_unavailable"),
    ],
)
def test_no_blind_paid_replay_or_credential_forwarding(trial, value, code):
    r = trial
    calls = provider(r, [value])
    r.model.replies = [FETCH, "我知道"]
    rid = run(r, "读一下 " + STATUS)
    assert len(calls) == 1 and calls[0].url.host == "api.x.com"
    assert result(r.model.calls[1], "read")["safe_code"] == code
    assert r.app.status(ROOM, ALICE, rid)["state"] == "committed" and not r.web.calls


def test_retry_after_outlives_budget_never_replays(trial):
    r = trial
    calls = provider(r, [httpx.Response(429, headers={"Retry-After": "900"})])
    r.model.replies = [FETCH, "没读到"]
    rid = run(r, "读一下 " + STATUS)
    assert len(calls) == 1 and r.app.status(ROOM, ALICE, rid)["state"] == "committed"


def test_x_and_tavily_have_separate_credentials_queries_and_coverage(trial):
    r = trial
    calls = provider(r, [feed()])
    r.model.replies = [tools(("one", "web_search", {"query": "聊天截图", "scope": "x"})), "找到帖子"]
    run(r, "帮我搜 X上的聊天截图")
    assert len(calls) == 1 and calls[0].url.path == "/2/tweets/search/recent"
    assert calls[0].url.params["query"] == "聊天截图 -is:retweet"
    assert "摘要" not in deliver(r).text
    other = provider(
        r, [{"results": [{"title": "近况", "url": "https://test.org", "content": "今日更新"}]}], cls=Tavily
    )
    r.model.replies = [tools(("two", "web_search", {"query": "城市 天气"})), "查到了"]
    run(r, "搜索 城市 天气", key="second")
    assert len(other) == 1 and other[0].url.host == "api.tavily.com"
    assert json.loads(other[0].content)["include_answer"] is False
    assert other[0].extensions["timeout"]["read"] >= 8 and deliver(r).text == "查到了"
    assert result(r.model.calls[-1],"two")["items"][0]["coverage"]=="snippet"


@pytest.mark.parametrize("suffix", ["不要使用 X", "别用 Twitter", "排除推特", "without X"])
def test_negative_channel_never_exposes_x(trial, suffix):
    r = trial
    calls = provider(r, [])
    r.web.pages = [[]]
    r.model.replies = [
        tools(("find", "web_search", {"query": "杭州天气", "scope": "web"})),
        "没有结果",
        "仍无",
    ]
    run(r, "请搜 杭州天气，" + suffix)
    assert not calls and len(r.web.calls) == 1
    assert r.web.calls[0][1] == "杭州天气"


def test_quoted_example_is_not_search_authority_or_route(trial):
    r = trial
    calls = provider(r, [])
    r.model.replies = ["语法正确"]
    run(r, "请解释 '搜 X private memo' 的语法")
    assert not calls and not r.web.calls and deliver(r).text == "语法正确"


def test_identical_paid_request_has_one_reservation_even_after_switching_media(trial):
    r = trial
    r.app.set_video(ROOM, enabled=True, max_images=3)
    r.app.grant(ROOM, ALICE, {"links.read", "web.search", "links.media"})
    r.web.allow_media = True
    calls = provider(r, [httpx.ReadTimeout("private")], cls=Tavily)
    r.model.replies = [
        tools(("one", "web_search", {"query": "聊天截图"})),
        tools(("two", "web_search", {"query": "聊天截图", "include_media": True})),
        "没读到",
    ]
    rid = run(r, "搜索 聊天截图")
    assert len(calls) == 1 and result(r.model.calls[-1], "two")["safe_code"] == "result_unknown"
    with r.app.store.read() as db:
        assert db.execute("SELECT count(*) FROM external_attempts WHERE run=?", (rid,)).fetchone()[0] == 1


def test_cooldown_across_beijing_midnight(trial):
    r = trial
    r.now[0] = 1_800_000_000_000 // 86400000 * 86400000 - 8 * 3600000 - 1000
    calls = provider(r, [httpx.Response(429, headers={"Retry-After": "900"})])
    r.model.replies = [FETCH, "没读到"]
    run(r, "读取 " + STATUS)
    deliver(r)
    r.now[0] += 2000
    r.model.replies = [FETCH, "没有"]
    run(r, "读取 " + STATUS.replace("234", "245"), key="new")
    assert len(calls) == 1 and result(r.model.calls[-1], "read")["safe_code"] == "rate_limited"


def test_public_media_attachments_retain_missing_ordinals():
    record = feed()
    record["data"][0]["attachments"]["media_keys"].insert(1, "missing")
    port = XPublic(
        TOKEN, daily=4, per_scope=4, transport=httpx.MockTransport(lambda _: httpx.Response(200, json=record))
    )
    page = port.post("234", 1).pages[0]
    assert page.image_ordinals == (1, 3) and page.image_slots == 3


PROFILE = "查一下这张截图里的 X 账号最近发了什么"


def screenshot(r, handles, values=None):
    from dataclasses import replace

    from .test_media import offer, picture, put

    r.app.set_media(ROOM, enabled=True)
    put(r, offer(r, "photo"), picture())
    calls = provider(r, values or [{"data": USER}, feed(token="page"), feed("555", "第二条")])
    received = []

    def recognize(data, *, timeout):
        assert data.startswith(b"\x89PNG") and 0 < timeout <= 5
        received.append(len(data))
        return handles

    r.web.ports = replace(r.web.ports, recognizer=recognize)
    return calls, received


@pytest.mark.parametrize("next_target", ["https://x.com/Alice", "link1"])
def test_corroborated_public_account_profile_uses_current_photo_and_one_account(trial, next_target):
    r = trial
    calls, ocr = screenshot(r, ["Alice"])

    def more():
        cursor = result(r.model.calls[-1], "page1")["cursor"]
        return tools(("page2", "web_fetch", {"target": next_target, "cursor": cursor}))

    r.model.replies = [tools(("page1", "web_fetch", {"target": "https://x.com/alice"})), more, "两次更新"]
    run(r, PROFILE, reply_to="photo")
    assert len(ocr) == 1 and len(calls) == 3 and "image_url" in str(r.model.calls[0])
    assert "alice" not in str(r.model.calls[0]).lower()
    assert "第二条" in str(r.model.calls[-1]) and "两次更新" in deliver(r).text
    assert [request.url.path for request in calls] == [
        "/2/users/by/username/alice",
        "/2/users/123/tweets",
        "/2/users/123/tweets",
    ]
    assert all(not request.content and "data:image" not in str(request.url) for request in calls)


@pytest.mark.parametrize("target", ["link1", "link2", "https://x.com/Bob"])
def test_profile_page_rejects_unissued_cursor_or_another_account(trial, target):
    r = trial
    calls, _ = screenshot(r, ["Alice"])

    def bad_page():
        cursor = result(r.model.calls[-1], "page1")["cursor"]
        return tools(("page2", "web_fetch", {"target": target, "cursor": "f" * 32 if target == "link1" else cursor}))

    r.model.replies = [tools(("page1", "web_fetch", {"target": "https://x.com/alice"})), bad_page, "只有第一页"]
    run(r, PROFILE, reply_to="photo")
    assert len(calls) == 2 and not r.web.calls
    assert "第二条" not in deliver(r).text


@pytest.mark.parametrize("handles", [[], ["alice", "bob"], ["bob"], ["wxid_example"], ["a/b"], ["settings"]])
def test_never_send_an_uncorroborated_identifier(trial, handles):
    r = trial
    calls, ocr = screenshot(r, handles)
    r.model.replies = [tools(("page1", "web_fetch", {"target": "https://x.com/alice"})), "我知道"]
    rid = run(r, PROFILE, reply_to="photo")
    assert ocr and not calls and not r.web.calls
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "ambiguous_account"
    assert deliver(r).kind=="text" and not r.app.delivery.claim(ROOM,"desk")


@pytest.mark.parametrize(
    "message",
    ["只告诉我截图中 X 账号写了什么，别联网", "这张图里的账号是谁", "帮我翻译“查询图里 X 账号的主页”"],
)
def test_identifying_local_content_never_grants_public_profile_lookup(trial, message):
    r = trial
    calls, ocr = screenshot(r, ["alice"])
    r.model.replies = ["仅看图片"]
    run(r, message, reply_to="photo")
    assert not ocr and not calls and not r.web.calls
    if "别联网" in message:
        assert "web_fetch" not in names(r.model.calls[0])
    assert "https://x.com/alice" not in str(r.model.calls[0])


@pytest.mark.parametrize("message", ["这位近况如何？", "最近他又画了些啥？"])
def test_screenshot_lookup_needs_proof_not_a_phrase(trial, message):
    calls, ocr = screenshot(trial, ["Alice"])
    trial.model.replies = [tools(("lookup", "web_fetch", {"target": "@Alice"})), "查到了。"]
    run(trial, message, reply_to="photo")
    assert len(ocr) == 1 and len(calls) == 2
    assert result(trial.model.calls[-1], "lookup")["safe_code"] == "ok"


def test_screenshot_mention_does_no_ocr_or_io_before_tool_call(trial):
    calls, ocr = screenshot(trial, ["Alice"])
    trial.model.replies = ["图片有点糊。"]
    run(trial, PROFILE, reply_to="photo")
    assert not calls and not ocr and not trial.web.calls


def paired_sources(r, values):
    x_calls = provider(r, values)
    port = r.web.ports.x
    web_calls = provider(
        r,
        [
            {
                "results": [
                    {"title": f"周报{i}", "url": f"https://public.example/{i}", "content": "公告周四发布。"}
                    for i in range(5)
                ]
            }
        ],
        cls=Tavily,
    )
    r.web.ports = Sources(x=port, tavily=r.web.ports.tavily)
    return x_calls, web_calls


def test_two_upstream_503s_explicit_fallback_and_repeated_diagnosis_survive_restart(trial):
    from .test_diagnostics import data, followup

    r = trial
    calls, other = paired_sources(r, [httpx.Response(503), httpx.Response(503)])

    def authorized():
        call = r.model.calls[-1]
        observed = json.loads(call["messages"][0]["content"])["previous_observations"][-1]["result"]
        assert observed["alternate_search"] == {"scope": "web", "query": "展览"}
        assert [a["detail"] for a in observed["attempts"]] == ["upstream_503"] * 2
        return tools(("second", "web_search", observed["alternate_search"]))

    r.model.replies = [
        tools(("first", "web_search", {"query": "展览", "scope": "x"})),
        authorized,
        "公告周四发布。",
    ]
    rid = run(r, "搜 X上的展览，失败就用普通网页搜索")
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "waiting_read"
    assert len(calls) == 1 and not other and not r.app.work_one()
    c = r.app.native_read
    r.app.close()
    r.app = r.reopen(c)
    r.now[0] += 650
    assert r.app.work_one() == rid
    assert len(calls) == 2 and len(other) == 1 and len(r.model.calls) == 3
    assert len(result(r.model.calls[-1], "second")["items"]) == 5
    text = deliver(r).text
    assert "周四" in text and all(i["coverage"] == "snippet" for i in result(r.model.calls[-1],"second")["items"])
    info = data(r, rid)
    assert info["status"] == "partial" and info["degraded"]
    for n in range(2):
        info = followup(r,f"why{n}")["last_issue"]
        assert "upstream_503" in str(info)
    assert len(r.model.calls) == 5 and len(calls) == 2 and len(other)==1


@pytest.mark.parametrize("mode", ["only", "unknown", "denied", "before", "different"])
def test_only_confirmed_fallback_accepts_a_new_public_query(trial, mode):
    r = trial
    values = {"unknown": httpx.ReadTimeout("private"), "denied": httpx.Response(403)}.get(mode, {"data": []})
    calls, other = paired_sources(r, [values])
    original = tools(("first", "web_search", {"scope": "x", "query": "展览"}))
    alternate = tools(
        (
            "second",
            "web_search",
            {"scope": "web", "query": "city exhibitions" if mode == "different" else "展览"},
        )
    )
    r.model.replies = ([alternate, original] if mode == "before" else [original, alternate]) + [
        "没找到",
        "暂无",
    ]
    run(r, "搜 X上的展览 城市" + ("，只用 X" if mode == "only" else "，没结果就换网页"))
    assert len(calls) == 1
    if mode == "different":
        assert len(other) == 1 and json.loads(other[0].content)["query"] == "city exhibitions"
        assert "周四" in str(result(r.model.calls[-1], "second")["items"])
    else:
        assert not other


@pytest.mark.parametrize("mode", ["current", "quoted", "cancel", "revoke"])
def test_image_to_three_pages_suspends_on_rate_limit_and_omits_repeat_items(trial, mode):
    r = trial
    calls, ocr = screenshot(
        r,
        ["Alice"],
        [
            {"data": USER},
            feed(token="second"),
            httpx.Response(429),
            feed(token="third"),
            feed("555", "最新通报", token="fourth"),
        ],
    )
    first = tools(("p1", "web_fetch", {"target": "https://x.com/alice"}))

    def second():
        cursor = result(r.model.calls[-1], "p1")["cursor"]
        return tools(("p2", "web_fetch", {"target": "https://x.com/alice", "cursor": cursor}))

    def third():
        data = json.loads(r.model.calls[-1]["messages"][0]["content"][0]["text"])
        latest = data["previous_observations"][-1]["result"]
        assert [a["detail"] for a in latest["attempts"]] == ["rate_limited", "ok"]
        assert not latest.get("items")
        return tools(("p3", "web_fetch", {"target": "https://x.com/alice", "cursor": latest["cursor"]}))

    r.model.replies = [first, second, third, "有这两次更新。"]
    rid = run(r, PROFILE, reply_to="photo" if mode != "current" else "")
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "waiting_read"
    assert len(calls) == 3 and ocr and "image_url" in str(r.model.calls[0])
    r.now[0] += 5199
    assert not r.app.work_one()
    if mode == "cancel":
        assert r.app.cancel(ROOM, ALICE, rid)
    if mode == "revoke":
        r.app.grant(ROOM, ALICE, set())
    r.now[0] += 1
    if mode in ("cancel", "revoke"):
        r.app.work_one()
        assert not r.app.delivery.claim(ROOM, "desk") and len(calls) == 3
        return
    assert r.app.work_one() == rid
    assert len(calls) == 5 and len(r.model.calls) == 4
    assert [c.url.params.get("pagination_token") for c in calls[1:]] == [None, "second", "second", "third"]
    assert "cursor" not in result(r.model.calls[-1], "p3")
    assert "最新通报" in str(r.model.calls[-1]) and "两次更新" in deliver(r).text
    assert not r.app.delivery.claim(ROOM, "desk")


def test_batch_cannot_preselect_an_alternate_channel_until_new_model_turn(trial):
    r = trial
    x_calls, fallback_calls = paired_sources(r, [httpx.Response(503), httpx.Response(503)])
    r.model.replies = [
        tools(
            ("a", "web_search", {"query": "展览", "scope": "x"}),
            ("b", "web_search", {"query": "展览", "scope": "web"}),
        ),
        tools(("c", "web_search", {"query": "展览", "scope": "web"})),
        "周四",
    ]
    rid = run(r, "搜 X上的展览，失败就用普通网页搜索")
    assert not fallback_calls
    r.now[0] += 650
    assert r.app.work_one() == rid
    earlier = json.loads(r.model.calls[1]["messages"][0]["content"])["previous_observations"]
    assert earlier[-1]["result"]["safe_code"] == "invalid_arguments"
    assert result(r.model.calls[2], "c")["safe_code"] == "ok"
    assert len(x_calls) == 2 and len(fallback_calls) == 1


def long_page():
    page = feed()
    page["data"] = [
        {
            "id": str(400 + i),
            "author_id": USER["id"],
            "text": f"第{i}篇头" + "甲" * 1499 + f"中段证据{i}" + "尾" * 1499 + f"第{i}篇末",
        }
        for i in range(10)
    ]
    return page


def test_long_page_keeps_all_posts_and_can_expand_just_one_without_refetching(trial):
    r = trial
    calls = provider(r, [{"data": USER}, long_page()])

    def choose_one():
        items = result(r.model.calls[-1], "read")["items"]
        assert len(items) == 10 and sum(len(i["text"]) for i in items) <= 8000
        for n, item in enumerate(items):
            assert f"第{n}篇头" in item["text"] and f"第{n}篇末" in item["text"]
            assert item["coverage"] == "excerpt" and item["citation"].endswith(str(400 + n))
            assert "中段证据" not in item["text"]
        return tools(("open", "web_fetch", {"target": items[4]["expand_ref"]}))

    r.model.replies = [
        FETCH,
        choose_one,
        "已核对第4篇中段证据4。",
    ]
    rid = run(r, "请阅读这个账号最近的帖子 " + HOME)
    assert not r.model.replies and len(calls) == 2 and not r.web.calls
    answer = deliver(r).text
    expanded = result(r.model.calls[-1], "open")
    assert "证据4" in answer and "证据4" in expanded["items"][0]["text"]
    assert expanded["items"][0]["citation"].endswith("/status/404") and "/status/" not in answer
    assert "证据5" not in str(expanded) and expanded["items"][0]["coverage"] == "article"
    assert len(r.model.calls) == 3
    with r.app.store.read() as db:
        assert db.execute("SELECT checkpoint FROM read_runs WHERE run=?", (rid,)).fetchone()[0] is None


def test_retry_recovers_search_request_per_cursor_but_never_exposes_remote_tokens(trial):
    r = trial
    calls = provider(
        r,
        [
            feed("200", "甲结果", "cursor-at-provider-one"),
            httpx.Response(503),
            feed("201", "乙结果", "cursor-at-provider-two"),
            feed("202", "乙的下一页"),
        ],
    )
    queries = ["北京 行星", "行星 北京"]

    def continue_second():
        message = r.model.calls[-1]["messages"][0]
        ops = json.loads(message["content"])["previous_observations"]
        a, b = (o["result"] for o in ops)
        assert [a["request"], b["request"]] == [{"scope": "x", "query": q} for q in queries]
        assert "cursor-at-provider" not in str(ops) and "not-a-real-token" not in str(ops)
        return tools(("more", "web_search", dict(b["request"], cursor=b["cursor"])))

    r.model.replies = [
        tools(*[(str(i), "web_search", {"scope": "x", "query": q}) for i, q in enumerate(queries)]),
        continue_second,
        "找到了下一页",
    ]
    rid = run(r, "搜 X上的北京 行星")
    assert len(calls) == 2
    r.app.close()
    r.app = r.reopen()
    r.now[0] += 650
    assert r.app.work_one() == rid
    assert len(calls) == 4
    assert calls[-1].url.params["next_token"] == "cursor-at-provider-two"
    assert "乙的下一页" in str(r.model.calls[-1]) and "找到了" in deliver(r).text
    with r.app.store.read() as db:
        assert "行星" not in str([tuple(row) for row in db.execute("SELECT * FROM diagnostic_steps")])


@pytest.mark.parametrize("actual", ["Alice", "Bob"])
def test_first_profile_reference_only_gets_local_guidance_before_corroboration(trial, actual):
    r = trial
    calls, ocr = screenshot(r, [actual])

    def correct():
        error = result(r.model.calls[-1], "mistake")
        assert error["safe_code"] == "invalid_arguments" and "账号" in error["hint"]
        assert not calls and not r.web.calls and actual.lower() not in str(error).lower()
        return tools(("verified", "web_fetch", {"target": "Alice"}))

    r.model.replies = [tools(("mistake", "web_fetch", {"target": "link1", "cursor": ""})), correct, "查到第一条。"]
    rid = run(r, PROFILE, reply_to="photo")
    assert len(ocr) == 1 and not r.web.calls
    if actual == "Alice":
        assert len(calls) == 2 and result(r.model.calls[-1], "verified")["cursor"]
    else:
        assert not calls and r.app.status(ROOM, ALICE, rid)["reason"] == "ambiguous_account"
