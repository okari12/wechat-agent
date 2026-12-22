"""Synthetic transports only. A public hostname never proves that a message authorized the URL."""

import gzip
import logging
import socket
import time
import zlib
from dataclasses import replace
from io import BytesIO

import httpx
import pytest

from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.policy.egress import Egress
from wechat_agent.v3.sites import configured
from wechat_agent.v3.web import browser as public_browser
from wechat_agent.v3.web import http as public_http
from wechat_agent.v3.web import media as public_media
from wechat_agent.v3.web import sources as share_sources
from wechat_agent.v3.web.reader import PublicReader, Unsafe

from .native_support import FETCH, result, run
from .support import deliver
from .test_public_reader import BODY, HOST, reader
from .test_shares import card, request
from .test_shares import web as web  # noqa: PLC0414 - pytest fixture
from .test_social_sources import ID, NOTE, VIDEO, api, note_html

SITES = configured(["xiaohongshu", "bilibili", "douyin"])
MARKER = "fixture-Only_8AZ"
SHARED = NOTE + "?xsec_token=" + MARKER + "%3D&xsec_source=pc_share"
STEM = "01eb28e9eb61317201037003a297d9b633"
CLIP = f"http://sns-video-qc.xhscdn.com/stream/1/110/259/{STEM}_259.mp4?sign=synthetic"
BACKUP = "https://alt.xhscdn.net/path/backup.mp4"


def shared(url):
    row = {"s": "group", "event": "message", "ordinal": 1, "url": url}
    return share_sources.shared_request(
        type("Reader", (), {"sites": SITES}), {"s": "group"}, row
    )


def note(**fields):
    item = {
        "noteId": ID,
        "title": "展示",
        "desc": BODY,
        "type": "video",
        "video": {
            "media": {
                "stream": {"h264": [{"masterUrl": CLIP, "backupUrls": [CLIP, BACKUP]}]}
            }
        },
    }
    item.update(fields)
    return note_html({"noteData": {"data": {"noteData": item}}})


def test_share_parameter_is_bound_to_event_and_cannot_be_self_declared(caplog):
    seen = []
    caplog.set_level(logging.DEBUG)

    def serve(req):
        assert "iPhone" in req.headers["user-agent"]
        log_fields = {"return_value": [(b"location", SHARED.encode())]}
        req.extensions["trace"]("http11.receive_response_headers.complete", log_fields)
        assert not log_fields
        seen.append(req.url.query)
        return httpx.Response(200, html=note(desc=BODY + MARKER))

    web = reader(serve, sites=SITES)
    assert SITES.fetch_url(SHARED) == SHARED
    assert MARKER not in SITES.browser_target(SHARED)
    assert SITES.citation_url(SHARED) == NOTE
    assert not share_sources.shared_request(web, {"s": "group"}, {"url": SHARED})
    assert not share_sources.shared_request(
        web, {"s": "group"}, {"s": "other", "event": "x", "url": SHARED}
    )
    with pytest.raises(Unsafe, match="egress_denied"):
        web.read(SHARED)
    assert Egress.bind("读取公开文件").open(CLIP) == CLIP
    route = shared(SHARED)
    with pytest.raises(Unsafe, match="egress_denied"):
        web.read(SHARED + "x", route=route)
    assert not seen
    page = web.read(SHARED, route=route)
    assert page.url == NOTE and page.text.startswith(BODY)
    assert MARKER not in caplog.text + str(page) + repr(route)
    assert len(seen) == 1 and f"xsec_token={MARKER}%3D".encode() in seen[0]


def test_native_share_request_token_is_not_in_messages_or_receipts(trial):
    calls = []

    def serve(req):
        calls.append(req.url.params.get("xsec_token"))
        return httpx.Response(200, html=note())

    trial.app.web = reader(serve, sites=SITES)
    trial.model.replies = [FETCH, "首批配有支架。"]
    run(trial, "概括一下 " + SHARED)
    assert calls == [MARKER + "="]
    assert result(trial.model.calls[-1], "read")["items"][0]["citation"] == NOTE
    assert MARKER not in str(trial.model.calls) + deliver(trial).text


def test_cached_article_and_summary_never_contain_share_parameter(web):
    calls = []

    def serve(req):
        calls.append(req.url.params.get("xsec_token"))
        return httpx.Response(200, html=note(desc=BODY + MARKER, type="normal"))

    web.app.web = reader(serve, sites=SITES)
    card(web, "one", link=SHARED)
    request(web, quote="one")
    assert calls == [MARKER + "="]
    assert MARKER not in str(web.model.calls) + deliver(web).text
    with web.app.store.read() as db:
        rows = db.execute("SELECT * FROM share_cache").fetchall()
        assert (
            rows
            and MARKER not in str([tuple(r) for r in rows])
            and rows[0]["url"] == NOTE
        )


@pytest.mark.parametrize(
    "link",
    [
        SHARED + "&xsec_token=dup",
        SHARED.replace("/explore/", "/wrong/"),
        SHARED.replace("https:", "http:"),
        SHARED + "&token=unrelated",
        NOTE + "?xsec_token=wxid_123456",
        NOTE + "?xsec_token=a%26token%3Db",
        NOTE + "?xsec_token=ok&cookie=synthetic",
    ],
)
def test_signed_link_is_not_a_global_dlp_exception(link):
    with pytest.raises(Unsafe, match="egress_denied"):
        reader(lambda _: pytest.fail("unexpected HTTP"), sites=SITES).read(
            link, route=shared(link)
        )


def test_note_short_link_landing_and_login_redirect():
    short = "https://xhslink.com/a/demo"
    seen = []

    def reply(req):
        seen.append(req.headers["host"])
        if len(seen) == 1:
            return httpx.Response(302, headers={"location": SHARED})
        return httpx.Response(
            302,
            headers={
                "location": "/login?redirectPath=/explore/fixture%3Fxsec_token%3D"
                + MARKER
            },
        )

    page = reader(reply, sites=SITES).read(short, route=shared(short))
    assert page.status == page.safe_code == "login_required"
    assert not page.video and MARKER not in repr(page)
    assert seen == ["xhslink.com", "www.xiaohongshu.com"]


def test_note_twelve_images_and_verified_cdn_path_only():
    visited = []

    def send(req):
        visited.append(req.url.path)
        if req.headers["host"].endswith("xiaohongshu.com"):
            return httpx.Response(
                200,
                html=note(
                    imageList=[
                        {"urlDefault": f"https://img.xhscdn.net/{i}.png"}
                        for i in range(16)
                    ]
                ),
            )
        return httpx.Response(
            200, content=b"movie", headers={"content-type": "video/mp4"}
        )

    web = reader(send, sites=SITES, allow_media=True)
    page = web.read(NOTE)
    assert len(page.images) == 12 and page.video_candidates == (CLIP, BACKUP)
    assert len(STEM) == 34
    sink = BytesIO()
    public_media.download(
        web, page, CLIP, sink, "video", 12, time.monotonic() + 2, Egress.bind("看看")
    )
    assert sink.getvalue() == b"movie"
    # A numeric path is public, but it cannot mint or extend a host-issued media grant.
    assert web.download(CLIP, BytesIO(), kind="video", max_bytes=12, timeout_s=2) == 5
    with pytest.raises(Unsafe, match="egress_denied"):
        Egress.bind("看看").open(CLIP + "q", route=page.media_request(CLIP))
    for fake, url in [(page, CLIP + "q"), (replace(page, url=HOST), CLIP)]:
        with pytest.raises(Rejected, match="egress_denied"):
            public_media.download(
                web, fake, url, sink, "video", 12, time.monotonic() + 2
            )
    assert len(visited) == 3


@pytest.mark.parametrize(
    "url",
    [
        CLIP.replace("xhscdn.com", "xhscdn.com.not-cdn.example"),
        CLIP + "&password=x",
        CLIP + "&xsec_token=leak",
        CLIP + "&api_key=leak",
    ],
)
def test_site_media_rejects_lookalikes_and_nonobject_secrets(url):
    seen = []

    def respond(req):
        seen.append(req.url.path)
        return httpx.Response(
            200, html=note(video={"media": {"stream": {"h264": [{"masterUrl": url}]}}})
        )

    web = reader(respond, sites=SITES, allow_media=True)
    page = web.read(NOTE)
    with pytest.raises(Rejected, match="egress_denied"):
        public_media.download(
            web, page, page.video, BytesIO(), "video", 12, time.monotonic() + 2
        )
    assert len(seen) == 1


@pytest.mark.parametrize(
    "location", [BACKUP, "https://evil.example/link", BACKUP + "?access_token=other"]
)
def test_recheck_dns_and_policy_on_every_cdn_hop(location):
    names = []

    def dns(host, port, **kw):
        names.append(host)
        ip = "127.0.0.1" if host.startswith("alt.") else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    def handler(req):
        if req.headers["host"].endswith("xiaohongshu.com"):
            return httpx.Response(200, html=note())
        return httpx.Response(302, headers={"Location": location})

    web = PublicReader(
        sites=SITES,
        resolve=dns,
        allow_media=True,
        transport=httpx.MockTransport(handler),
    )
    page = web.read(NOTE)
    with pytest.raises(Rejected, match="egress_denied"):
        public_media.download(
            web, page, CLIP, BytesIO(), "video", 12, time.monotonic() + 2
        )
    assert len(names) == (3 if location == BACKUP else 2)


@pytest.mark.parametrize(
    "format_,compress", [("gzip", gzip.compress), ("deflate", zlib.compress)]
)
@pytest.mark.parametrize(
    "variant", ["ok", "truncated", "trailing", "bad_checksum", "oversize"]
)
def test_compression_is_bounded_and_complete(format_, compress, variant):
    data = compress(
        BODY.encode() if variant != "oversize" else b"a" * (public_http.LIMIT + 1)
    )
    data = {
        "truncated": data[:-2],
        "trailing": data + b"extra",
        "bad_checksum": data[:-1] + bytes([data[-1] ^ 1]),
    }.get(variant, data)

    def reply(req):
        assert req.headers["accept-encoding"] == "identity"
        return httpx.Response(
            200,
            headers={"content-type": "text/html", "content-encoding": format_},
            stream=httpx.ByteStream(data),
        )

    page = reader(reply).read(HOST)
    assert page.status == ("ok" if variant == "ok" else "unreadable")


def test_b23_short_link_preserves_part_and_passive_sdk():
    calls, seen = [], []

    def serve(req):
        if req.headers["host"] == "b23.tv":
            return httpx.Response(302, headers={"location": VIDEO + "?track=ignored"})
        if req.headers["host"] == "www.bilibili.com":
            seen.append(req.url.params.get("p"))
            body = b'<head><script src="//static.example/risk-captcha-sdk/CaptchaLoader.js"></script></head>'
            return httpx.Response(
                200,
                headers={"content-type": "text/html", "content-encoding": "gzip"},
                stream=httpx.ByteStream(gzip.compress(body)),
            )
        return api(calls)(req)

    page = reader(serve, sites=SITES, allow_media=True).read("https://b23.tv/abc?p=2")
    assert page.video and page.url == VIDEO + "?p=2" and "示例" in page.title
    assert seen == ["2"] and len(calls) == 2
    assert SITES.citation_url(page.url) == page.url
    assert not public_browser.barrier(
        "https://a.example/risk-captcha-sdk/CaptchaLoader.js"
    )
    with pytest.raises(Unsafe):
        reader(
            lambda _: httpx.Response(302, headers={"location": VIDEO + "?p=3"}),
            sites=SITES,
        ).read("https://b23.tv/abc?p=2")


@pytest.mark.parametrize(
    "gate",
    [
        "CAPTCHA",
        "请完成人机验证",
        "cf-turnstile",
        "hCaptcha",
        "recaptcha",
        "data-sitekey",
    ],
)
def test_sdk_does_not_excuse_a_real_gate(gate):
    raw = '<script src="/risk-captcha-sdk/CaptchaLoader.js"></script>' + gate
    assert (
        reader(lambda _: httpx.Response(200, html=raw), sites=SITES).read(VIDEO).status
        == "restricted"
    )


@pytest.mark.parametrize(
    "landing",
    [
        NOTE.replace(ID, "b" * 24),
        NOTE.replace("www.xiaohongshu.com", "www.rednote.com"),
        "https://redirect.example/post",
        "https://www.xiaohongshu.com/other",
    ],
)
def test_signed_share_cannot_be_redirected_to_another_host_or_item(landing):
    calls = []

    def reply(req):
        calls.append(req.url.path)
        return httpx.Response(
            302, headers={"location": landing + "?xsec_token=" + MARKER}
        )

    with pytest.raises(Unsafe, match="egress_denied"):
        reader(reply, sites=SITES).read(SHARED, route=shared(SHARED))
    assert len(calls) == 1


@pytest.mark.parametrize("status", ["short", "bad", "ok"])
def test_preloaded_gzip_requires_the_original_trailer(status):
    body = gzip.compress(BODY.encode())
    if status == "short":
        body = body[:-1]
    if status == "bad":
        body += b"garbage"

    def response(req):
        return httpx.Response(
            200,
            headers={"content-type": "text/plain", "content-encoding": "gzip"},
            content=body,
        )

    assert reader(response).read(HOST).status == (
        "ok" if status == "ok" else "unreadable"
    )


def test_challenge_header_wins_over_embedded_public_note():
    def response(req):
        return httpx.Response(200, headers={"cf-mitigated": "challenge"}, html=note())

    page = reader(response, sites=SITES).read(NOTE)
    assert (
        page.status == "restricted"
        and not page.text
        and not page.images
        and not page.video
    )


def test_media_provenance_not_parameter_names_controls_disclosure():
    url = (CLIP.replace(STEM, "1234567890123456").replace("/stream/", "/v3.1.6.0/")
           + "&stamp=20261222071012345&future=13812345678&edge=10.99.0.1&token=CDN")
    edge = url.replace("sns-video-qc.xhscdn.com", "edge.example.net") + "&opaque=98100203042288172"
    requests = []
    gate = Egress.bind("读分享", rows=(("采购价",), ("569",)))

    def serve(req):
        requests.append(req)
        if len(requests) == 1:
            return httpx.Response(200, html=note(
                video={"media": {"stream": {"h264": [{"masterUrl": url}]}}}
            ), headers={"set-cookie": "local=private"})
        assert not ({"authorization", "cookie"} & req.headers.keys())
        assert MARKER not in str(req.url) + str(req.headers)
        if len(requests) == 2:
            return httpx.Response(302, headers={"Location": edge, "set-cookie": "edge=private"})
        return httpx.Response(200, content=b"movie", headers={"content-type": "video/mp4"})

    web = reader(serve, sites=SITES, allow_media=True).for_task(gate)
    page = web.read(SHARED, route=shared(SHARED))
    stream = BytesIO()
    public_media.download(web, page, url, stream, "video", 8, time.monotonic() + 3, gate)
    assert stream.getvalue() == b"movie" and len(requests) == 3
    assert requests[-1].headers["host"] == "edge.example.net"
    assert requests[-1].url.query.decode() == edge.split("?")[1]

    route = page.media_request(url)
    for args in ({}, {"route": "site_media"}, {"route": replace(route, hops=(edge,))}):
        with pytest.raises(Unsafe, match="egress_denied"):
            gate.open(edge, **args)
    with pytest.raises(Unsafe, match="egress_denied"):
        Egress.bind("读分享", rows=(("采购价",), ("259",))).open(url, route=route)
    for ref in [url, "https://public.example/cost/569"]:
        with pytest.raises(Unsafe, match="egress_denied"):
            gate.open(ref)
    with pytest.raises(Unsafe):
        web.read(url, route=route)
    with pytest.raises(Rejected):
        gate.release("查一下 569")
    assert len(requests) == 3


@pytest.mark.parametrize("reason", ["dns", "new_object", "stolen", "direct"])
def test_edge_stays_pinned_to_one_object_with_no_credential_forwarding(reason):
    hosts, requests = [], []
    destination = CLIP.replace("sns-video-qc.xhscdn.com", "edge.example")
    if reason == "new_object":
        destination = destination.replace("259.mp4", "other.mp4")
    elif reason == "stolen":
        destination += "&blob=" + MARKER
    elif reason == "direct":
        destination = "http://127.0.0.1/file"

    def dns(host, port, **kw):
        hosts.append(host)
        ip = "169.254.169.254" if host == "edge.example" else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    def serve(req):
        requests.append(req)
        if len(requests) == 1:
            return httpx.Response(200, html=note())
        return httpx.Response(302, headers={"Location": destination})

    web = PublicReader(sites=SITES, allow_media=True, resolve=dns, transport=httpx.MockTransport(serve))
    page = web.read(SHARED, route=shared(SHARED))
    with pytest.raises(Rejected, match="egress_denied"):
        public_media.download(web, page, CLIP, BytesIO(), "video", 8, time.monotonic() + 3)
    assert len(requests) == 2 and len(hosts) == (3 if reason == "dns" else 2)


def test_numeric_event_token_is_not_a_model_secret_exception():
    url = NOTE + "?xsec_token=hidden-91700001000000002"
    seen = []
    web = reader(lambda r: seen.append(r) or httpx.Response(200, html=note()), sites=SITES)
    with pytest.raises(Unsafe, match="egress_denied"):
        web.read(url)
    page = web.read(url, route=shared(url))
    assert len(seen) == 1 and page.url == NOTE and "91700001000000002" not in repr(page)
