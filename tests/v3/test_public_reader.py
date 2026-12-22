"""Isolated HTTP transport. No DNS, credentials, network or real platform data in these tests."""
import socket

import httpx
import pytest

from wechat_agent.v3.web.reader import PublicReader, Unsafe, public_url

HOST = "https://reading.example/post"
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


@pytest.mark.parametrize("suffix", ["?q=Acme+Labs", "?q=35.00", "?q=%2533%2535"])
def test_private_table_fields_are_checked_again_before_each_hop(suffix):
    from wechat_agent.v3.policy.egress import Egress

    requests = []

    def respond(request):
        requests.append(request.url.path)
        if request.url.path == "/post":
            return httpx.Response(302, headers={"location": "/results" + suffix})
        return httpx.Response(200, text=BODY)

    source = reader(respond)
    bound = source.for_task(Egress.bind("查型号", rows=[["客户", "采购价"], ["Acme Labs", 35]]))
    with pytest.raises(Unsafe):
        bound.read(HOST)
    assert requests == ["/post"]
    # The unrelated request has a separate policy even when using this very same HTTP transport.
    assert source.for_task(Egress.bind("读这条链接")).read(HOST).status == "ok"
    assert requests == ["/post", "/post", "/results"]
