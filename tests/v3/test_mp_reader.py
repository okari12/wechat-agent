"""An article needs real js_content. A redirect to a verification URL is terminal."""

import gzip
import time

import httpx
import pytest

from wechat_agent.v3.public_browser import Broker, Stop
from wechat_agent.v3.public_http import LIMIT, Unsafe
from wechat_agent.v3.sites import configured

from .test_public_reader import BODY, reader

URL = "https://mp.weixin.qq.com/s/fixture"


@pytest.mark.parametrize("compressed", [False, True])
def test_article_over_limit_never_returns_partial_text(compressed):
    raw = b"x" * (LIMIT + 1)

    def serve(req):
        return httpx.Response(
            200,
            headers={
                "content-type": "text/html",
                "content-encoding": "gzip" if compressed else "identity",
            },
            stream=httpx.ByteStream(gzip.compress(raw) if compressed else raw),
        )

    assert reader(serve).http.get(URL, end=time.monotonic() + 3)[1:] == (413, "", "")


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
