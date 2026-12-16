"""Offline regression tests for quoted shares."""
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from wechat_agent.storage.db import Database
from wechat_agent.core.links import ShareCard
from wechat_agent.tools import web
from wechat_agent.types import ToolResult

A = "https://www.xiaohongshu.com/goods-detail/abcdefabc001234567890001"
B = "https://www.xiaohongshu.com/goods-detail/abcdefabc001234567890002"
WEIBO = "https://weibo.com/1234/Example123"
OTHER = "https://x.com/example/status/1234"


@pytest.fixture
def ctx(tmp_path):
    web.clear_url_result_cache()
    db = Database(tmp_path / "agent.db")
    provider = Mock()
    provider.chat.return_value.content = "unrelated"
    yield SimpleNamespace(db=db, scope=SimpleNamespace(scope_id="g", scope_type="group"),
                          event_id="q", provider=provider,
                          config=SimpleNamespace(media_dir=tmp_path, max_video_mb=30, video_target_mb=14),
                          deadline_monotonic=0, raw_args="")
    db.close()
    web.clear_url_result_cache()


def add(ctx, eid, content, *, kind="text", account="a", scope="g", ref="", quote="", when=1):
    with ctx.db.transaction() as c:
        c.execute("INSERT INTO normalized_messages "
                  "(event_id,account_id,scope_id,sender_id,sender_name,is_bot,msg_type,content,refer_event_id,"
                  "refer_summary,source_time,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                  (eid,account,scope,"user","Tester",int(eid.startswith("bot:")),kind,content,ref,quote,when,when))


def shares(ctx):
    web.save_last_share(ctx.db, "g", {"url": OTHER, "platform": "x", "text": "unrelated"})
    add(ctx, "a", "分享商品一\n链接：" + A, kind="card")
    add(ctx, "bot:a", "第一件商品的页面信息未能完整读取。", when=2)
    add(ctx, "b", "分享商品二\n链接：" + B, kind="card", when=3)
    add(ctx, "bot:b", "第二件商品的页面信息未能完整读取。", when=4)


@pytest.mark.parametrize("ref,quote,url", [
    ("a", "商品一", A), ("bot:a", "第一条", A),
    ("", "助手：第二件商品的页面信息未能完整读取。", B),
])
def test_read_url_binds_exact_quoted_card_or_its_reply(ctx, monkeypatch, ref, quote, url):
    shares(ctx)
    add(ctx, "q", "多少钱", kind="quote", ref=ref, quote=quote, when=5)
    read = Mock(return_value=ToolResult(ok=True))
    monkeypatch.setattr(web, "_h_url_summary", read)
    web._h_read_url(ctx, {"url": "", "focus": "售价"})
    read.assert_called_once_with(ctx, {"url": url, "focus": "售价"})


@pytest.mark.parametrize("failure", ["missing", "ambiguous", "account", "scope", "burst"])
def test_unknown_target_never_reuses_unrelated_cache(ctx, monkeypatch, failure):
    shares(ctx)
    quote = "助手：这条分享的完整描述和商品信息。"
    if failure == "ambiguous":
        for key in ("c", "d"):
            add(ctx, key, A if key == "c" else B)
            add(ctx, "bot:" + key, quote.split("：")[1])
    if failure in {"account", "scope"}:
        add(ctx, "foreign", A, **{failure: "other"})
    if failure == "burst":
        add(ctx, "q", "上面的商品价格呢", when=6)
    else:
        add(ctx, "q", "价格呢", kind="quote", quote=quote,
            ref="foreign" if failure in {"account", "scope"} else "", when=6)
    read = Mock()
    monkeypatch.setattr(web, "_h_url_summary", read)
    result = web._h_read_url(ctx, {})
    assert not result.ok and result.error == "share_target_unclear"
    assert not read.called and not ctx.provider.chat.called


def test_explicit_url_preserves_focus(ctx, monkeypatch):
    read = Mock(return_value=ToolResult(ok=True))
    monkeypatch.setattr(web, "_h_url_summary", read)
    web._h_read_url(ctx, {"url": WEIBO, "focus": "来源"})
    read.assert_called_once_with(ctx, {"url": WEIBO, "focus": "来源"})


def test_match_quoted_original_card_without_server_id(ctx):
    shares(ctx)
    add(ctx, "q", "多少钱", kind="quote", quote="昵称：分享商品一\n链接：" + A, when=5)
    assert web._share_target(ctx) == A


@pytest.mark.parametrize("when,expected", [(10, A), (86401, "")])
def test_unquoted_request_uses_only_recent_share(ctx, when, expected):
    add(ctx, "a", A, kind="card")
    add(ctx, "q", "上面的商品价格呢", when=when)
    assert web._share_target(ctx) == expected


@pytest.mark.parametrize("url,title", [(WEIBO, "Sina Visitor System"), (A, "小红书")])
def test_placeholder_never_passed_to_model(ctx, monkeypatch, url, title):
    page = {"url": url, "title": title, "content": title, "image_urls": []}
    monkeypatch.setattr(web, "fetch_url_text", lambda *a, **kw: page)
    monkeypatch.setattr(web, "parse_xiaohongshu_rich", lambda *a, **kw: None)
    monkeypatch.setattr(web, "render_public_share", lambda *a, **kw: None, raising=False)
    ctx.provider.chat.return_value.content = "错误摘要"
    text, items, _ = web.build_auto_url_reply(provider=ctx.provider, url=url,
        media_dir=ctx.config.media_dir, card=ShareCard(url, "示例标题", ""))
    assert not ctx.provider.chat.called and not items
    assert title not in text and "示例标题" in text and "分享卡片" in text
    assert not web._h_read_url(ctx, {"url": url}).ok


@pytest.mark.parametrize(("url", "body"), [
    (A, "商品甲\n页面标价 ¥59\n已售 20"),
    (WEIBO, "这是微博原帖正文。"),
])
def test_shared_read_path_strips_tracking_and_serves_real_content(ctx, monkeypatch, url, body):
    render = Mock(return_value=body)
    monkeypatch.setattr(web, "render_public_share", render, raising=False)
    monkeypatch.setattr(web, "fetch_url_text", lambda *a, **kw: {"title": "小红书", "content": "小红书"})
    monkeypatch.setattr(web, "parse_xiaohongshu_rich", lambda *a, **kw: None)
    dirty = url + "?share_id=fixture#other"
    text, items, rec = web.build_auto_url_reply(provider=ctx.provider, url=dirty, media_dir=ctx.config.media_dir)
    assert body in text and "fixture" not in text and not items
    assert rec["url"] == url and render.call_args.args[0] == url
    assert not ctx.provider.chat.called
    res = web._h_read_url(ctx, {"url": url})
    assert res.ok and body in res.llm_summary and render.call_count == 1
    web.clear_url_result_cache()
    res = web._h_read_url(ctx, {"url": dirty})
    assert res.ok and body in res.llm_summary and render.call_count == 2


def test_no_cached_failure_or_cross_group_caption(ctx, monkeypatch):
    render = Mock(side_effect=[None, "成功获取的正文"])
    monkeypatch.setattr(web, "render_public_share", render, raising=False)
    def send(title):
        return web.build_auto_url_reply(provider=ctx.provider, url=WEIBO,
            media_dir=ctx.config.media_dir, card=ShareCard(WEIBO, title, ""))
    assert "上个群" in send("上个群")[0]
    text = send("本群")[0]
    assert "成功获取的正文" in text and "上个群" not in text
    assert render.call_count == 2


def test_expired_budget_and_content_filter(ctx, monkeypatch):
    render = Mock(return_value="OnlyFans #nsfw porn")
    monkeypatch.setattr(web, "render_public_share", render, raising=False)
    ctx.deadline_monotonic = time.monotonic() + .5
    assert not web._h_read_url(ctx, {"url": WEIBO}).ok
    assert not render.called
    ctx.deadline_monotonic = 0
    assert web._h_read_url(ctx, {"url": WEIBO}).data["nsfw_blocked"]
    assert not ctx.provider.chat.called


def test_known_visitor_page_never_reaches_generic_summary(ctx, monkeypatch):
    monkeypatch.setattr(web, "fetch_url_text", lambda *a, **kw: {
        "title": "Sina Visitor System", "content": "Sina Visitor System", "image_urls": [],
        "url": "https://passport.weibo.com/visitor/"})
    reply = web.build_auto_url_reply(provider=ctx.provider, url="https://t.cn/example",
                                     media_dir=ctx.config.media_dir)
    assert not ctx.provider.chat.called
    assert "验证" in reply[0] and "Sina Visitor" not in reply[0]


def test_short_link_resolves_to_product_instead_of_summarizing_an_empty_page(ctx, monkeypatch):
    link = "https://xhslink.com/example"
    monkeypatch.setattr(web, "parse_xiaohongshu_rich", lambda *a, **kw: None)
    monkeypatch.setattr(web, "fetch_url_text", lambda *a, **kw: {
        "url": A + "?share_id=fixture", "title": "小红书", "content": "小红书", "image_urls": []})
    render = Mock(return_value="商品甲\n页面标价：¥59")
    monkeypatch.setattr(web, "render_public_share", render, raising=False)
    text = web.build_auto_url_reply(provider=ctx.provider, url=link, media_dir=ctx.config.media_dir)[0]
    assert "¥59" in text and "fixture" not in text and render.call_args.args[0] == A
    assert not ctx.provider.chat.called


def test_product_cache_expires_after_five_minutes(ctx, monkeypatch):
    render = Mock(side_effect=["商品甲 ¥59", "商品甲 ¥79"])
    monkeypatch.setattr(web, "render_public_share", render, raising=False)
    now = time.time()
    monkeypatch.setattr(web.time, "time", lambda: now)
    monkeypatch.setattr(web, "parse_xiaohongshu_rich", lambda *a, **kw: None)
    monkeypatch.setattr(web, "fetch_url_text", lambda *a, **kw: {"url": A, "title": "", "content": ""})
    web.build_auto_url_reply(provider=ctx.provider, url=A, media_dir=ctx.config.media_dir)
    now += 301
    assert "¥79" in web._h_read_url(ctx, {"url": A}).llm_summary


def _record_card(ctx, eid, url=A, title="另一篇 " + OTHER, desc="实际描述", *, account="a", scope="g"):
    add(ctx, eid, f"[分享卡片] {title}\n摘要：{desc}\n链接：{url}", kind="card")
    with ctx.db.transaction() as c:
        c.execute("INSERT INTO inbound_events(event_id,account_id,scope_id,raw_msg_type,raw_payload,received_at) "
                  "VALUES(?,?,?,'49',?,1)", (eid, account, scope,
                  f"<msg><appmsg><title>{title}</title><des>{desc}</des><url>{url}</url></appmsg></msg>"))


@pytest.mark.parametrize("ref", ["card", "bot:card", ""])
def test_followup_prefers_bound_card_target_and_local_description(ctx, monkeypatch, ref):
    _record_card(ctx, "card")
    add(ctx, "bot:card", "未能读取原页", when=2)
    add(ctx, "q", "多少钱", kind="quote" if ref else "text", ref=ref, when=3)
    assert web._share_target(ctx) == A
    monkeypatch.setattr(web, "render_public_share", lambda *a, **kw: None)
    reply = web._h_read_url(ctx, {"focus": "价格"})
    assert "实际描述" in reply.llm_summary and "分享卡片" in reply.llm_summary
    assert reply.data["source"] == "share_card" and "未能读取原页面" in reply.llm_summary
    assert OTHER not in reply.llm_summary and not reply.outbound_media
    assert not web._URL_RESULT_CACHE and not ctx.provider.chat.called


@pytest.mark.parametrize("bad", ["account", "scope"])
def test_never_joins_raw_card_from_wrong_account_or_scope(ctx, bad, monkeypatch):
    _record_card(ctx, "card", **{bad: "foreign"})
    add(ctx, "q", "多少钱", kind="quote", ref="card")
    monkeypatch.setattr(web, "render_public_share", lambda *a, **kw: None)
    result = web._h_read_url(ctx, {})
    assert "实际描述" not in result.llm_summary
    assert not ctx.provider.chat.called


def test_same_post_with_two_tracking_links_is_not_an_ambiguous_pair(ctx):
    add(ctx, "first", "https://twitter.com/example/status/1234?s=20", when=1)
    add(ctx, "second", OTHER + "?s=19", when=2)
    add(ctx, "q", "刚才的事呢", when=3)
    assert web._share_target(ctx) == OTHER + "?s=19"


@pytest.mark.parametrize("host", ["notx.com", "x.com.example.org", "www.twitter.com.example.org"])
def test_only_platform_hosts_share_post_identity_and_parser(ctx, monkeypatch, host):
    imitation = "https://" + host + "/example/status/1234"
    assert web.canonicalize_social_url(imitation) != web.canonicalize_social_url(OTHER)
    parse = Mock(return_value=None)
    monkeypatch.setattr(web, "parse_twitter_rich", parse)
    monkeypatch.setattr(web, "summarize_url", lambda *a, **kw: "普通文章")
    assert web._h_read_url(ctx, {"url": imitation}).ok
    assert web.build_auto_url_reply(provider=ctx.provider, url=imitation, media_dir=ctx.config.media_dir)[0] == "普通文章"
    parse.assert_not_called()


@pytest.mark.parametrize("arg", ["a", "t", "s", "p", "sig", "token", "lang"])
def test_generic_query_values_are_content_identity(arg):
    base = "https://example.org/post?"
    assert web.canonicalize_social_url(base + arg + "=1") != web.canonicalize_social_url(base + arg + "=2")


def test_no_shared_result_for_access_bearing_links(ctx, monkeypatch):
    resolve = Mock(side_effect=["第一份", "第二份"])
    monkeypatch.setattr(web, "summarize_url", resolve)
    url = "https://example.org/test?token=fixture"
    for scope, expected in (("ga", "第一份"), ("gb", "第二份")):
        result, _, _ = web.build_auto_url_reply(provider=ctx.provider, media_dir=ctx.config.media_dir,
                                                url=url, db=ctx.db, scope_id=scope)
        assert result == expected
    assert not web._URL_RESULT_CACHE


def test_bad_ports_and_embedded_credentials_cannot_use_social_cache(ctx, monkeypatch):
    fetch = Mock()
    monkeypatch.setattr(web, "parse_twitter_rich", fetch)
    for url in ("https://example.org:bad/path", "https://secret:token@x.com/example/status/1234"):
        assert not web.canonicalize_social_url(url)
        assert not web._h_read_url(ctx, {"url": url}).ok
        assert not web.build_auto_url_reply(provider=ctx.provider, media_dir=ctx.config.media_dir, url=url)[0]
    fetch.assert_not_called()
    assert not ctx.provider.chat.called


@pytest.mark.parametrize("reason", ["expired", "other-account", "disabled", "signed"])
def test_old_or_private_records_cannot_satisfy_new_read(ctx, monkeypatch, reason):
    url = OTHER + ("?auth_key=fixture" if reason == "signed" else "")
    add(ctx, "p", url)
    add(ctx, "q", url, account="b" if reason == "other-account" else "a")
    ctx.config.url_cache_ttl_s = 3600
    def record(*a, **kw):
        return "原文", (), {"url": url, "text": "原文", "platform": "x"}

    parse = Mock(side_effect=record)
    monkeypatch.setattr(web, "parse_twitter_rich", parse)
    ctx.event_id = "p"
    assert web._h_read_url(ctx, {"url": url}).ok
    web.clear_url_result_cache()
    ctx.event_id = "q"
    if reason == "disabled":
        ctx.config.url_cache_ttl_s = 0
    if reason == "expired":
        with ctx.db.transaction() as c:
            c.execute("UPDATE kv_state SET updated_at=0 WHERE key='last_share:g'")
    assert web._h_read_url(ctx, {"url": url}).ok
    assert parse.call_count == 2


def test_multi_part_video_key_is_distinct():
    video = "https://www.bilibili.com/video/BV123456789a"
    assert web.canonicalize_social_url(video) != web.canonicalize_social_url(video + "?p=2")


@pytest.mark.parametrize("part", [1, 2, 3])
def test_bilibili_reads_requested_episode_or_declines(ctx, monkeypatch, part):
    import json

    data = {"title": "两段", "duration": 600, "cid": 7,
            "pages": [{"page": 1, "part": "开头", "cid": 7, "duration": 90},
                      {"page": 2, "part": "结尾", "cid": 8, "duration": 30}]}
    api = Mock(return_value=("", {}, json.dumps({"data": data}).encode()))
    monkeypatch.setattr(web, "_fetch_with_per_hop_ssrf_guard", api)
    url = "https://www.bilibili.com/video/BV123456789a?p=" + str(part)
    result = web.parse_bilibili_rich(url, ctx.config.media_dir, max_duration_s=100)
    if part == 3:
        assert result is None and api.call_count == 1
    else:
        assert "cid=" + str(6 + part) + "&" in api.call_args.args[0]
        assert ("开头" if part == 1 else "结尾") in result[0]
        assert web.canonicalize_social_url(result[2]["url"]) == web.canonicalize_social_url(url)
