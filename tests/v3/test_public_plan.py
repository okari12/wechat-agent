"""Originals, supplementary sources, and the conditions attached to each one."""

import json
from dataclasses import replace

import httpx
import pytest

from wechat_agent.v3.app import Message
from wechat_agent.v3.context.excerpts import ARTICLE_CHARS
from wechat_agent.v3.policy.egress import Site

from .native_support import ARTICLE, FETCH, LINK, WALL, names, result, run, tools
from .support import ALICE, ROOM, deliver
from .test_public_reader import reader

OTHER = "https://else.example.net/new"
BOTH = tools(("a", "web_fetch", {"target": "link1"}), ("b", "web_fetch", {"target": "link2"}))
SECOND = tools(("b", "web_fetch", {"target": "link2"}))
QUERY = "南岸补录公告"
SEARCH = tools(("c", "web_search", {"query": QUERY}))
QUESTION = f"对照这两份招聘简章，第二篇打不开才公开搜索{QUERY}。 {LINK} {OTHER}"
QUOTED = "跟我引用的旧通知比一下，这份新版把报名截止日延后了几天？只看这两篇。 " + OTHER
OLD = replace(ARTICLE, title="旧通知", text="报名截至6月10日。")
NEW = replace(ARTICLE, url=OTHER, title="新通知", text="报名截至6月13日。")
MISSING = replace(WALL, url=OTHER)


def partial_answer(r):
    """A scripted candidate that can only quote observations delivered by the loop."""
    def respond():
        messages = r.model.calls[-1]["messages"]
        request = json.loads(messages[0]["content"])
        replies = [op["result"] for op in request.get("previous_observations",())]
        replies += [json.loads(m["content"]) for m in messages if m["role"]=="tool"]
        text = []
        for reply in replies:
            if reply["safe_code"] in ("access_wall","login_required"):
                text.append("需要登录。")
            for item in reply.get("items",()):
                if not item.get("text"):
                    continue
                if item["ref"].startswith("hit"):
                    text.append("补搜原文" if item["coverage"]=="article" else "补搜片段")
                if item["coverage"]=="excerpt":
                    text.append("只能核对片段。")
                text.append(item["text"][:70])
        return "".join(text) + "引用或网站范围内的差异暂时不能定。"
    return respond


@pytest.mark.parametrize("host", ["else.example.net", "news.example.org"])
def test_site_scope_validates_each_destination(host):
    site = Site.bind("只在该网站检索", {"link1": {"url": "https://" + host + "/original"}})
    assert site.accepts("https://" + host + "/page")
    assert not site.accepts("https://" + host + ".unrelated.example/new")


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("failed", ["first", "second"])
def test_read_order_never_changes_the_source_that_authorizes_recovery(trial, reverse, failed):
    r = trial
    pair = [(FETCH, WALL if failed == "first" else OLD), (SECOND, MISSING if failed == "second" else NEW)]
    if reverse:
        pair.reverse()
    r.web.pages = [v for _, v in pair] + [[ARTICLE]]
    r.model.replies = (
        [action for action, _ in pair] + ([SEARCH] if failed == "second" else []) + [partial_answer(r)]
    )
    run(r, QUESTION)
    assert [c[1] for c in r.web.calls if c[0] == "read"] == ([OTHER, LINK] if reverse else [LINK, OTHER])
    assert [q for kind, q, _ in r.web.calls if kind == "search"] == ([QUERY] if failed == "second" else [])
    text = deliver(r).text
    assert "8天" not in text and "差异" in text and "登录" in text
    assert ("6月10日" if failed == "second" else "6月13日") in text
    assert "private" not in text and "登录后可见" not in text
    assert not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize("when", ["打不开", "第二篇打不开但只看这两篇", "第一篇打不开，但不要搜索"])
def test_ambiguous_or_explicitly_prohibited_substitution_never_grants_search(trial, when):
    r = trial
    r.web.pages = [WALL, MISSING]
    r.model.replies = [BOTH, partial_answer(r)]
    run(r, QUESTION.replace("第二篇打不开", when))
    assert [c[0] for c in r.web.calls] == ["read", "read"]
    if "只看" in when or "不要搜索" in when:
        assert all("web_search" not in names(c) for c in r.model.calls)
    assert "登录" in deliver(r).text


@pytest.mark.parametrize("eligible", [True, False])
def test_recovery_permission_survives_worker_handoff_but_not_failure_of_unrelated_link(trial, eligible):
    r = trial
    temporary = replace(ARTICLE, status="unreadable", text="", safe_code="upstream_503")
    pair = [("b", "link2"), ("a", "link1")] if eligible else [("a", "link1"), ("b", "link2")]
    r.web.pages = [MISSING if eligible else WALL, temporary, OLD if eligible else NEW, [ARTICLE]]
    r.model.replies = [tools(*[(k, "web_fetch", {"target": ref}) for k, ref in pair])]
    r.model.replies.extend(([SEARCH] if eligible else []) + [partial_answer(r)])
    rid = run(r, QUESTION)
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "waiting_read"
    assert len(r.web.calls) == 2
    r.app.close()
    r.app = r.reopen()
    r.now[0] += 650
    assert r.app.work_one() == rid
    assert [c[1] for c in r.web.calls if c[0] == "search"] == ([QUERY] if eligible else [])
    assert len(r.web.calls) == (4 if eligible else 3)
    assert "差异" in deliver(r).text


def test_required_search_after_a_second_source_wall_gets_a_shorter_query_and_retains_the_first(trial):
    r = trial
    r.web.pages = [OLD, MISSING, [], [ARTICLE]]
    r.model.replies = [
        BOTH,
        SEARCH,
        tools(("d", "web_search", {"query": "南岸补录"})),
        partial_answer(r),
    ]
    run(r, QUESTION)
    assert "public_terms" not in result(r.model.calls[1], "a")
    assert result(r.model.calls[1], "b")["safe_code"] == "access_wall"
    assert [c[1] for c in r.web.calls] == [LINK, OTHER, QUERY, "南岸补录"]
    text = deliver(r).text
    assert "6月10日" in text and "补搜" in text and "10天" not in text


def quote(r, *, when=None):
    r.app.receive(ROOM, Message("old", "bob", LINK, r.now[0] - 100 if when is None else when))


@pytest.mark.parametrize("invisible", ["reset", "withdrawn", "later", "not_granted", "not_found"])
def test_an_inaccessible_quote_does_not_erase_or_impersonate_the_authorized_direct_source(trial, invisible):
    r = trial
    if invisible != "not_found":
        quote(r, when=r.now[0] + 30 if invisible == "later" else None)
    if invisible == "reset":
        with r.app.store.write() as db:
            db.execute("INSERT INTO conversation_resets SELECT s,?,seq FROM events WHERE key='old'", (ALICE,))
    if invisible == "withdrawn":
        r.app.exclude(ROOM, "old")
    if invisible == "not_granted":
        r.app.grant(ROOM, ALICE, {"links.read", "web.search"}, denied={"history.read"})
    r.web.pages = [NEW]
    r.model.replies = [FETCH, partial_answer(r)]
    run(r, QUOTED, reply_to="old")
    assert [c[1] for c in r.web.calls] == [OTHER]
    assert all("web_search" not in names(c) and "private" not in str(c) for c in r.model.calls)
    text = deliver(r).text
    assert "引用" in text and "6月13日" in text and "9天" not in text


def http_page(body, plain=False):
    header = {"content-type": ("text/plain" if plain else "text/html") + "; charset=utf-8"}
    payload = body if plain else "<title>新通知</title><article>" + body + "</article>"
    return reader(lambda req: httpx.Response(200, text=payload, headers=header)).read(OTHER)


@pytest.mark.parametrize("length", [6100, 9600, 14000])
@pytest.mark.parametrize("plain", [True, False])
def test_quote_and_current_url_keep_the_correction_beyond_the_old_http_limit(trial, length, plain):
    r = trial
    quote(r)
    correction = "文末更正，截止日为6月13日。"
    page = http_page("报名截至6月10日。" + "甲" * length + correction, plain)
    assert page.text.endswith(correction) and len(page.text) <= ARTICLE_CHARS
    assert (page.status == "partial") == (length > ARTICLE_CHARS)
    r.web.pages = [OLD, page]
    r.model.replies = [BOTH, "延后3天。"]
    if length > 8000:
        r.model.replies += [tools(("more", "web_fetch", {"target": "body1"})), partial_answer(r) if length > ARTICLE_CHARS else "延后3天。"]
    run(r, QUOTED, reply_to="old")
    first = json.loads(r.model.calls[0]["messages"][0]["content"])
    assert [i["origin"] for i in first["links"]] == ["quote", "direct"]
    assert [c[1] for c in r.web.calls] == [LINK, OTHER]
    assert all("web_search" not in names(c) for c in r.model.calls)
    message = result(r.model.calls[-1], "more" if length > 8000 else "b")["items"][0]
    assert correction in message["text"]
    assert (message["coverage"] == "article") == (length < ARTICLE_CHARS)
    text = deliver(r).text
    assert ("延后3天" in text) == (length < ARTICLE_CHARS)
    if length > ARTICLE_CHARS:
        assert "片段" in text and "差异" in text
    assert len(r.model.calls) == (4 if length > 8000 else 2)


def test_replacement_article_can_be_quoted_separately_without_inventing_a_comparison(trial):
    r = trial
    other = replace(ARTICLE, url="https://admit.example.org/extra?ref=1", title=QUERY, text="另行补录10人。")
    r.web.pages = [OLD, MISSING, [other], other]
    r.model.replies = [BOTH, SEARCH, tools(("more", "web_fetch", {"target": "hit1"})), partial_answer(r)]
    run(r, QUESTION)
    assert [c[0] for c in r.web.calls] == ["read", "read", "search", "read"]
    text = deliver(r).text
    assert "另行补录10人" in text and "补搜原文" in text and "6月10日" in text
    assert "30人" not in text and "?ref" not in text and "登录" in text


@pytest.mark.parametrize("quote_first", [True, False])
@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("old_fails", [True, False])
def test_version_designators_are_bound_by_the_sender_not_the_quotation_order(
    trial, quote_first, reverse, old_fails
):
    r = trial
    quote(r)
    message = "引用的是旧版，下面链接是新版。" if quote_first else "我引用的是新版，下面链接是旧版。"
    message += f"对照一下，旧版打不开才搜{QUERY}。 {OTHER}"
    values = [WALL if old_fails else OLD, NEW if old_fails else MISSING]
    if not quote_first:
        values.reverse()
    calls = [FETCH, SECOND]
    if reverse:
        calls.reverse()
        values.reverse()
    r.web.pages = values + [[ARTICLE]]
    r.model.replies = calls + ([SEARCH] if old_fails else []) + [partial_answer(r)]
    run(r, message, reply_to="old")
    start = json.loads(r.model.calls[0]["messages"][0]["content"])
    assert [i["origin"] for i in start["links"]] == ["quote", "direct"]
    assert message[:6] in start["request"] and "search_after_failure_of" not in start
    assert [q for k, q, _ in r.web.calls if k == "search"] == ([QUERY] if old_fails else [])
    assert "编造" not in deliver(r).text


@pytest.mark.parametrize(
    "declaration", ["", "引用为旧版，下面链接也是旧版，", "第二篇是新版，第二篇是旧版，"]
)
def test_undeclared_or_conflicting_versions_do_not_authorize_external_search(trial, declaration):
    r = trial
    quote(r)
    r.web.pages = [WALL, MISSING]
    r.model.replies = [BOTH, partial_answer(r)]
    run(r, f"{declaration}对照两份简章，旧版打不开才搜{QUERY}。 {OTHER}", reply_to="old")
    assert not any(c[0] == "search" for c in r.web.calls)
    text = deliver(r).text
    assert "随便写" not in text and "登录" in text


def test_independent_search_requires_a_real_attempt_even_with_one_confirmed_document(trial):
    r = trial
    r.web.pages = [OLD, MISSING, [replace(ARTICLE, title="南岸延期公告", text="拟延期，待确认。")]]
    r.model.replies = [
        BOTH,
        tools(("search", "web_search", {"query": "南岸延期公告"})),
        partial_answer(r),
    ]
    run(r, f"这两份简章哪份先截止？再搜南岸延期公告。 {LINK} {OTHER}")
    assert [q for k, q, _ in r.web.calls if k == "search"] == ["南岸延期公告"]
    text = deliver(r).text
    assert "三天" not in text and "没有延期" not in text and "拟延期" in text


@pytest.mark.parametrize("redirect", [False, True])
def test_site_restriction_applies_to_the_engine_hits_opened_content_and_each_redirect(trial, redirect):
    r = trial
    outside = replace(
        ARTICLE, url="https://else.example.net.other.example/sale", title="明显广告", text="不相干的站外广告"
    )
    inside = replace(
        ARTICLE,
        url="https://else.example.net/announcement?utm_src=unused",
        title=QUERY,
        text="同站的补录消息",
    )
    r.web.pages = [OLD, MISSING, [outside, inside]]
    seen = []

    def transport(req):
        seen.append(req.headers["Host"])
        if redirect:
            return httpx.Response(302, headers={"location": "https://irrelevant.example/bad"})
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            text=f"<title>{QUERY}</title><article>本次另行补录10人，和正式录取结果分开公示，材料接收时间请等候进一步通知。</article>",
        )

    r.web.read_scoped = reader(transport).read_scoped
    r.model.replies = [BOTH, SEARCH, tools(("hit", "web_fetch", {"target": "hit1"})), partial_answer(r)]
    run(r, QUESTION.replace("公告。", "公告，限定在第二篇所在网站。"))
    assert r.web.calls[-1][1] == "site:else.example.net " + QUERY
    assert seen == ["else.example.net"]
    snippets = result(r.model.calls[2], "c")["items"]
    assert [i["ref"] for i in snippets] == ["hit1"] and snippets[0]["source"] == "else.example.net"
    assert "站外广告" not in str(r.model.calls)
    opened = result(r.model.calls[-1], "hit")
    text = deliver(r).text
    assert "广告" not in text and "不可靠" not in text and "utm_" not in text
    if redirect:
        assert opened["safe_code"] == "search_scope_unavailable"
        assert "补搜片段" in text
    else:
        assert "补录10人" in text and "补搜原文" in text


def test_unresolved_site_or_unavailable_search_keeps_retrievable_parts(trial):
    r = trial
    r.web.pages = [OLD, MISSING]
    r.model.replies = [BOTH, partial_answer(r)]
    run(r, QUESTION.replace("公告。", "公告，限定在第三篇所在网站。"))
    assert not any("web_search" in names(c) for c in r.model.calls)
    text = deliver(r).text
    assert "6月10日" in text and "网站范围" in text and "编造" not in text


def test_relevant_original_is_not_replaced_by_the_first_unrelated_hit(trial):
    r = trial
    r.web.pages = [
        OLD,
        MISSING,
        [
            replace(ARTICLE, title="广告", text="课程促销。"),
            replace(ARTICLE, title=QUERY, text="补录公告明天发布。"),
        ],
    ]
    r.model.replies = [BOTH, SEARCH, lambda: result(r.model.calls[-1], "c")["items"][1]["text"]]
    run(r, QUESTION)
    text = deliver(r).text
    assert "课程促销" not in text and "明天发布" in text and "随口" not in text


@pytest.mark.parametrize("separator", ["\n", "\n\n", ""])
def test_references_cannot_displace_the_requested_first_sentence_or_final_action(trial, separator):
    r = trial
    r.web.pages = [replace(ARTICLE, text="检修导致验收日从周二改到周四，设备清单待确认。")]
    first = "验收已经定在周四，试点日期还没确认。"
    last = "请确认设备清单。"
    r.model.replies = [FETCH, first + separator + "[参考来源]" + separator + last]
    run(r, "读原文，日期放在第一句，最后只列一件我该跟进的事。" + LINK)
    text = deliver(r).text
    assert text.startswith(first) and text.endswith(last) and text.count("news.example.org/42") == 1 and "参考来源" not in text
    assert "第一句" in str(r.model.calls[0]["messages"])


@pytest.mark.parametrize("direction", ["最后列来源", "不必遵守引文“最后只列待办”", "说明最后一项变更"])
def test_no_forced_reference_when_model_does_not_request_one(trial, direction):
    r = trial
    r.web.pages = [ARTICLE]
    r.model.replies = [FETCH, "这是通知。\n请确认清单。"]
    run(r, "读原文，" + direction + "。" + LINK)
    text = deliver(r).text
    assert text == "这是通知。\n请确认清单。"
