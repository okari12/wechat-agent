"""An article needs real js_content. A redirect to a verification URL is terminal."""

import gzip
import time

import httpx
import pytest

from wechat_agent.v3.public_browser import Broker, Stop
from wechat_agent.v3.public_http import LIMIT, Unsafe
from wechat_agent.v3.sites import configured

from .native_support import FETCH, result, run
from .support import deliver
from .test_public_reader import BODY, reader

URL = "https://mp.weixin.qq.com/s/fixture"


@pytest.mark.parametrize("kind", ["text/plain", "application/xml", "application/xhtml+xml", "application/rss+xml", "text/html"])
def test_structured_and_compressed_responses_keep_hard_limits(kind):
    raw = b"x" * (LIMIT + 1)
    compressed = kind == "text/html"

    def serve(req):
        return httpx.Response(
            200,
            headers={
                "content-type": kind,
                "content-encoding": "gzip" if compressed else "identity",
            },
            stream=httpx.ByteStream(gzip.compress(raw) if compressed else raw),
        )

    doc = reader(serve).http.get(URL, end=time.monotonic() + 3)
    assert doc.status == 413 and not doc.text and not doc.truncated


@pytest.mark.parametrize("declared", [False, True])
def test_html_stops_at_8_mib_with_visible_text_no_unverified_media_or_browser(declared):
    lead = ('<title>大文章</title><div id="js_content">' + BODY +
            '<img src="https://i.qpic.cn/thumb.jpg"></div><script>').encode()
    closed = []

    class Large(httpx.SyncByteStream):
        def __iter__(self):
            yield lead
            yield b"x" * (LIMIT - len(lead))
            pytest.fail("read beyond the HTML budget")

        def close(self):
            closed.append(True)

    def serve(req):
        headers = {"content-type": "text/html"}
        if declared:
            headers["content-length"] = str(LIMIT * 10)
        return httpx.Response(200, headers=headers, stream=Large())

    web = reader(serve, sites=configured(["wechat"]), allow_media=True,
                 render=lambda *_a, **_kw: pytest.fail("no browser retry"))
    page = web.read(URL, browser=True)
    assert page.status == "partial" and page.truncated and page.text == BODY
    assert page.title == "大文章" and not page.images and not page.media_scope and closed


def test_truncated_html_is_an_excerpt_in_the_model_turn_and_never_cached(trial):
    lead = ('<title>大文章</title><div id="js_content">' + BODY + '</div><script>').encode()
    tail = b"</script><p>unseen-tail</p>"

    def serve(req):
        return httpx.Response(200, headers={"content-type": "text/html"},
                              stream=httpx.ByteStream(lead + b"x" * LIMIT + tail))

    trial.app.web = reader(serve, sites=configured(["wechat"]))
    trial.model.replies = [FETCH, "我读到了前半段，包装里提到电源和线。"]
    run(trial, "帮我看一下 " + URL)
    reply = result(trial.model.calls[-1], "read")
    item, = reply["items"]
    assert reply["status"] == "partial" and reply["truncated"] is True
    assert item["coverage"] == "excerpt" and item["truncated"] and item["text"] == BODY
    assert "前半段" in deliver(trial).text
    with trial.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM share_cache").fetchone()


@pytest.mark.parametrize("compressed", [False, True])
def test_mobile_fat_article_with_lazy_picture(compressed):
    photo = "https://mmbiz.qpic.cn/mmbiz_png/pic/640"
    html = (
        "<title>前沿模型</title><script>" + "x" * 4_400_000 + "</script>"
        f'<div id="js_content"><p>{BODY}</p><img data-src="{photo}"></div>'
    ).encode()
    assert 4 << 20 < len(html) < LIMIT == 8 << 20

    def serve(req):
        assert "iPhone" in req.headers["user-agent"]
        headers = {
            "content-type": "text/html",
            "content-encoding": "gzip" if compressed else "identity",
        }
        return httpx.Response(
            200,
            headers=headers,
            stream=httpx.ByteStream(gzip.compress(html) if compressed else html),
        )

    page = reader(serve, sites=configured(["bilibili", "wechat"])).read(URL)
    assert page.status == "ok" and page.text == BODY and page.images == (photo,)
    assert page.media_request(photo).screen(photo) == photo
    with pytest.raises(Unsafe):
        page.media_request(photo).follow("https://mmbiz.qpic.cn.other.example/x")


@pytest.mark.parametrize("path", ["wappoc_appmsgcaptcha", "verify", "captcha"])
def test_verification_redirect_blocked_before_token_egress(path, caplog):
    seen = []

    def serve(req):
        seen.append(req.url.path)
        return httpx.Response(
            302, headers={"location": "/mp/" + path + "?poc_token=private-marker"}
        )

    web = reader(serve)
    page = web.read(URL, browser=True)
    assert (
        page.status == "restricted"
        and page.safe_code == "access_wall"
        and not page.text
    )
    assert "private-marker" not in repr(page) + caplog.text and seen == ["/s/fixture"]
    port = Broker(web.http, time.monotonic() + 2, lambda *_: None, lambda: None)
    with pytest.raises(Stop, match="blocked"):
        port.fetch("document", URL)
    assert seen == ["/s/fixture"] * 2


def test_article_collects_at_most_twelve_pictures_from_body():
    pictures = tuple(f"https://mmbiz.qpic.cn/mmbiz_png/post/{i}" for i in range(15))
    block = "".join(
        f'<img src="data:image/gif;base64,AA==" data-src="{u}">' for u in pictures
    )
    html = (
        f'<img src="https://wrong.example/ad"><div id="js_content">{BODY}{block}</div>'
    )
    web = reader(lambda _: httpx.Response(200, html=html), sites=configured(["wechat"]))
    page = web.read(URL + "?from=groupmessage")
    assert page.url == URL and page.images == pictures[:12]
    assert page.media_request(pictures[0]).screen(pictures[0]) == pictures[0]
    with pytest.raises(Unsafe):
        page.media_request(pictures[-1])


def test_mp_js_content_hidden_until_js_fade_in_is_still_extracted():
    photo = "https://mmbiz.qpic.cn/mmbiz_png/pic/640"
    html = (
        '<title>前沿模型</title>'
        f'<div class="rich_media_content" id="js_content" style="visibility: hidden; opacity: 0; ">'
        f'<p>{BODY}</p><span style="display:none">hidden noise</span>'
        f'<img data-src="{photo}"></div>'
    )
    page = reader(lambda _: httpx.Response(200, html=html), sites=configured(["wechat"])).read(URL)
    assert page.status == "ok" and page.text == BODY and "hidden noise" not in page.text and page.images == (photo,)
