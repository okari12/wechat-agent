"""Public media discovery and bounded streaming use the same pinned transport as page reads."""
from io import BytesIO

import httpx
import pytest

from wechat_agent.v3.public_http import Unsafe
from .test_public_reader import BODY, HOST, reader


def test_only_bounded_visible_media_hints_no_script_or_private_paths():
    raw = f"""<title>样例</title><meta property="og:video" content="/main.mp4?sig=abc">
           <meta property="og:image" content="https://public.example/cover.jpg">
           <script><video src="https://forged.example/clip"></video></script>
           <article>{BODY}<img src="file:///a"><img src="/b.png"><img src="/b.png">
           <img src="/c.png"><img src="/d.png"><img src="/e.png"></article>"""
    page = reader(lambda _: httpx.Response(200, html=raw)).read(HOST)
    assert page.video == "https://reading.example/main.mp4?sig=abc"
    assert page.images == ("https://public.example/cover.jpg", "https://reading.example/b.png",
                           "https://reading.example/c.png", "https://reading.example/d.png")
    assert page.text == BODY and "sig" not in page.text


def test_fallback_video_source_and_login_wall_does_not_publish_links():
    content = '<article>{}<video><source src="//cdn.example/clip"></video></article>'
    normal = reader(lambda _: httpx.Response(200, html=content.format(BODY))).read(HOST)
    assert normal.video == "https://cdn.example/clip"
    login = reader(lambda _: httpx.Response(200, html=content.format("请登录后查看"))).read(HOST)
    assert login.status == "login_required" and not login.video and not login.images


def test_pinned_stream_respects_redirects_identity_encoding_and_no_cookie():
    calls = []

    def respond(r):
        calls.append(r.headers["host"])
        assert r.url.host == "93.184.216.34" and r.headers["host"] == r.extensions["sni_hostname"]
        assert "cookie" not in r.headers and "authorization" not in r.headers
        if r.url.path == "/post":
            return httpx.Response(302, headers={"location": "https://cdn.example/a", "set-cookie": "demo=1"})
        return httpx.Response(200, content=b"clip", headers={"content-type": "video/mp4"})

    dest = BytesIO()
    assert reader(respond, allow_media=True).download(HOST, dest, kind="video", max_bytes=4, timeout_s=8) == 4
    assert calls == ["reading.example", "cdn.example"] and dest.getvalue() == b"clip"


@pytest.mark.parametrize("status,headers", [
    (302, {"location": "https://private.example/a"}), (403, {}), (200, {"content-type": "image/png"}),
    (200, {"content-type": "video/mp4", "content-length": "22222"}),
    (200, {"content-type": "text/html"}), (200, {"content-type": "video/mp4", "content-length": "3"}),
    (200, {"content-type": "video/mp4", "content-encoding": "other"}),
])
def test_stream_rejects_invalid_or_claimed_oversize_before_use(status, headers):
    dest = BytesIO()
    web = reader(lambda _: httpx.Response(status, headers=headers, content=b"clip"), allow_media=True)
    with pytest.raises((Unsafe, OSError)):
        web.download(HOST, dest, kind="video", max_bytes=4, timeout_s=5)


def test_no_content_length_stream_stops_at_limit():
    class Body(httpx.SyncByteStream):
        def __iter__(self):
            yield b"abcd"
            yield b"e"
            pytest.fail("read beyond budget")

    content = lambda _: httpx.Response(200, headers={"content-type": "image/png"}, stream=Body())
    dest = BytesIO()
    with pytest.raises(Unsafe):
        reader(content, allow_media=True).download(HOST, dest, kind="image", max_bytes=4, timeout_s=5)
    assert len(dest.getvalue()) <= 4


def test_mp4_response_is_metadata_only_on_page_read():
    class Body(httpx.SyncByteStream):
        def __iter__(self):
            pytest.fail("do not download attachments before policy")

    content = lambda _: httpx.Response(200, headers={"content-type": "video/mp4"}, stream=Body())
    page = reader(content).read(HOST)
    assert page.video == HOST and page.channel == "video" and not page.text
