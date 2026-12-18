"""Isolated HTTP transport. No DNS, credentials, network or real platform data in these tests."""
import socket

import httpx
import pytest

from wechat_agent.v3.public_reader import PublicReader, Unsafe, public_url, redact, target
from wechat_agent.v3.sites import configured

BROWSER_SITES = configured(('weibo', 'xiaohongshu'))

HOST = "https://reading.example/post"
POST = "https://weibo.com/1234/Abcdef"
PRODUCT = "https://www.xiaohongshu.com/goods-detail/" + "a"*24
BODY = "今天评测的是便携屏幕。屏幕接口改成了双口，首批提供支架。包装里还包括电源和一条线。"


def resolve(host, port, **kw):
    ip = "127.0.0.1" if host == "private.example" else "93.184.216.34"
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]


def reader(handler, **kw):
    return PublicReader(transport=httpx.MockTransport(handler), resolve=resolve, **kw)


@pytest.mark.parametrize("url", [
    "file:///tmp/something", "http://user:password@reading.example/page", "https://private.example:2333/",
    "javascript:bad", "https://reading.example\\\\@private.example/page", "http://localhost/",
    "https://127.0.0.1/", "http://[::1]/path", "https://example.com/foo\nbar", "https://example.com/"+"x"*3000,
])
def test_untrusted_native_url_has_a_strict_shape(url):
    with pytest.raises(Unsafe):
        public_url(url)


def test_tracking_only_removal_preserves_resource_identity_and_no_signature_in_public_reference():
    assert BROWSER_SITES.target(POST+"?share_token=hidden#old") == POST
    assert BROWSER_SITES.target(PRODUCT+"?token=hidden") == PRODUCT
    assert target(HOST+"?utm_source=test&p=1#section") == HOST+"?p=1"
    assert target(HOST+"?version=2") != target(HOST+"?version=3")
    assert redact(HOST+"?private=secret#extra") == HOST


def test_each_redirect_pins_public_dns_preserves_hostname_and_discards_cookies():
    calls = []

    def respond(req):
        calls.append(req.url.path)
        assert req.url.host == "93.184.216.34"
        assert req.extensions["sni_hostname"] == "reading.example"
        assert req.headers["Host"] == "reading.example" and not req.headers.get("cookie")
        if req.url.path == "/post":
            return httpx.Response(302, headers={"location": "/read", "set-cookie": "demo=notforwarded"})
        return httpx.Response(200, text=f"<title>小测试</title><body><script>隐藏内容</script>"
                                      f"<article>{BODY}</article></body>", headers={"content-type": "text/html"})

    result = reader(respond).read(HOST, timeout_s=2)
    assert result.status == "ok" and result.url == "https://reading.example/read"
    assert "隐藏内容" not in result.text and BODY in result.text and result.title == "小测试"
    assert calls == ["/post", "/read"]


def test_no_second_hop_to_nonpublic_address_or_header_leak():
    calls = []

    def respond(req):
        calls.append(1)
        return httpx.Response(302, headers={"location": "http://private.example/page"})

    with pytest.raises(Unsafe):
        reader(respond).read(HOST)
    assert len(calls) == 1


@pytest.mark.parametrize("status,content,expected", [
    (401, "", "login_required"), (403, "", "restricted"), (429, "", "restricted"),
    (404, "", "unreadable"), (200, "请登录后查看全文", "login_required"),
    (200, "点击按钮完成安全验证", "restricted"), (200, "", "unreadable"),
    (200, "<html><title>仅有标题</title></html>", "partial"),
])
def test_access_walls_are_never_considered_article_text(status, content, expected):
    result = reader(lambda req: httpx.Response(status, text=content, headers={"content-type": "text/html"})).read(HOST)
    assert result.status == expected
    if expected != "partial":
        assert not result.text and not result.title


@pytest.mark.parametrize("page", [POST, PRODUCT])
def test_browser_only_for_exact_public_targets_and_only_after_incomplete_original(page):
    calls = []
    def render(url, *, timeout):
        calls.append(url)
        return BODY
    blank = lambda req: httpx.Response(200, text="<html><body></body></html>", headers={"content-type":"text/html"})
    backend = reader(blank, render=render, sites=BROWSER_SITES)
    result = backend.read(page + "?share_token=hidden", browser=True)
    assert result.text == BODY and result.channel == "browser"
    assert backend.read(page, browser=False).status == "unreadable"
    assert backend.read(HOST, browser=True).status == "unreadable"
    assert calls == [page]
    full = reader(lambda req: httpx.Response(200, text=BODY), render=render, sites=BROWSER_SITES)
    assert full.read(page, browser=True).channel == "http"
    assert calls == [page]


def test_too_large_response_or_unknown_encoding_does_not_reach_parser():
    for headers in ({"content-length": "99999999"}, {"content-encoding": "unknown"}):
        page = reader(lambda req: httpx.Response(200, headers=headers, content=b"text"))
        assert page.read(HOST).status == "unreadable"


def test_search_result_sources_are_public_and_bound_to_actual_result():
    html = ('<a class="result__a" href="https://reading.example/article?utm_source=sample">新发布</a>'
            '<a class="result__snippet">新版本改进了处理流程，增加了字段验证。</a>'
            '<a class="result__a" href="http://private.example/secret">内部链接</a>'
            '<a class="result__snippet">不能出现在回复</a>')
    result = reader(lambda req: httpx.Response(200, text=html, headers={"content-type":"text/html"})).search("新发布")
    assert len(result) == 1 and result[0].title == "新发布"
    assert result[0].url == "https://reading.example/article"


def test_short_product_caption_and_price_survive_dynamic_rendering():
    backend = reader(lambda req: httpx.Response(200, text="小红书"),
                     sites=BROWSER_SITES, render=lambda url, *, timeout: "便携支架 页面标价 58 元")
    page = backend.read(PRODUCT, browser=True)
    assert page.channel == "browser" and "58" in page.text and page.status == "partial"


def test_timeout_is_not_silently_converted_into_an_empty_article():
    def timeout(req):
        raise httpx.ReadTimeout("timeout")
    with pytest.raises(TimeoutError):
        reader(timeout).read(HOST)


def test_direct_browser_rejects_a_verification_screen_even_if_it_is_long():
    backend = reader(lambda req: httpx.Response(200, text="小红书"),
                     sites=BROWSER_SITES, render=lambda url, *, timeout: "安全验证" + "无法读取"*6)
    page = backend.read(PRODUCT, browser=True)
    assert page.status == "restricted" and not page.text


def test_browser_worker_uses_active_venv_when_dedicated_environment_is_absent(monkeypatch):
    from types import SimpleNamespace
    import sys
    from wechat_agent.tools import public_share

    calls = []
    monkeypatch.setattr(public_share.Path, "is_file", lambda path: str(path) == sys.executable)
    monkeypatch.setattr(public_share.subprocess, "run",
                        lambda cmd, **kw: calls.append((cmd, kw)) or SimpleNamespace(returncode=0, stdout=BODY))
    monkeypatch.setenv("WECHAT_V3_MODEL_KEY", "not-for-renderer")
    assert public_share.render_public_share(PRODUCT+"?token=private", active_python=True) == BODY
    cmd, kw = calls[0]
    assert cmd[0] == sys.executable and "-I" in cmd and kw["input"] == PRODUCT
    assert "WECHAT_V3_MODEL_KEY" not in kw["env"] and "private" not in str(calls)


@pytest.mark.parametrize("budget", [1.5, 12])
def test_one_slow_search_transport_cannot_spend_the_fallback_deadline(monkeypatch, budget):
    from types import SimpleNamespace
    from wechat_agent.v3 import public_reader, public_http

    now = [100.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    for module in (public_reader, public_http):
        monkeypatch.setattr(module, "time", clock)
    web = PublicReader(allow_search=True)
    calls = []

    def fetch(url, *, end):
        calls.append((url, end))
        if len(calls) == 1:
            now[0] = end
            raise TimeoutError()
        public_http.remaining(end)
        return url, 200, "text/xml", (
            "<rss><channel><item><title>发布</title><link>https://reading.example/n</link>"
            "<description>修复消息队列</description></item></channel></rss>"
        )

    monkeypatch.setattr(web.http, "get", fetch)
    monkeypatch.setattr(web.http, "pin", lambda url, end: public_http.remaining(end))
    hits = web.search("发布", timeout_s=budget)
    assert [h.title for h in hits] == ["发布"]
    assert len(calls) == 2 and calls[0][0] != calls[1][0]
    assert calls[0][1] <= 100 + min(3, budget / 2)
    assert calls[1][1] == 100 + budget


def test_rate_limited_search_uses_second_channel_without_repeating_the_first():
    hosts = []

    def respond(request):
        hosts.append(request.headers["host"])
        if len(hosts) == 1:
            return httpx.Response(429)
        payload = ("<rss><channel><item><title>更新</title><link>https://reading.example/article</link>"
                   "<description>支持补录</description></item></channel></rss>")
        return httpx.Response(200, text=payload, headers={"content-type": "application/rss+xml"})

    hits = reader(respond).search("更新")
    assert [h.text for h in hits] == ["支持补录"]
    assert len(set(hosts)) == len(hosts) == 2


def test_article_with_only_a_public_picture_is_partial_material():
    raw = '<article><img src="/fig.png"><img src="file:///private/image"></article>'
    page = reader(lambda req: httpx.Response(200, text=raw, headers={"content-type": "text/html"})).read(HOST)
    assert page.status == "partial" and not page.title and not page.text
    assert page.images == ("https://reading.example/fig.png",)
