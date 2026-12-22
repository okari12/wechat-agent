"""Local API contracts, no live endpoints or account configuration."""
import json
from dataclasses import replace

import httpx
import pytest

from wechat_agent.v3.contracts import Message
from wechat_agent.v3.sites.commands import standalone
from wechat_agent.v3.sites.services import Amagi, SearXNG, Sources

from .native_support import result, run
from .support import ALICE, ROOM, deliver
from .test_media import picture
from .test_media_acquisition import NotAnImage, decorated, image_port, ledger
from .test_read_assets import SEARCH, approved
from .test_read_assets import gallery as gallery  # noqa: PLC0414
from .test_share_media import pick
from .test_share_media import visual as visual  # noqa: PLC0414
from .test_shares import seed
from .test_shares import web as web  # noqa: PLC0414

SERVER = "http://127.0.0.1:18790"
CMD = "ˇt7Ped3cw76ub9Š"
BV = "BV1GJ411x7h7"
IDENT = "7123456789012345678"


@pytest.mark.parametrize("addr", [
    "https://public.example", "http://127.0.0.1.evil.invalid", "http://169.254.169.254",
    "http://user@127.0.0.1", "http://127.0.0.1:99999", "http://172.32.1.1", "https://8.8.8.8",
    "http://127.0.0.1/api", "http://[fd00::1]", "http://127.0.0.1#external",
])
def test_no_arbitrary_origins(addr):
    for port in (SearXNG, Amagi):
        with pytest.raises(ValueError):
            port(addr)


def test_two_endpoints_are_opt_in(monkeypatch):
    for key in ("WECHAT_V3_SEARXNG_URL", "WECHAT_V3_AMAGI_URL"):
        monkeypatch.delenv(key, raising=False)
    assert Sources.configured([], 0, 0) == Sources()
    with pytest.raises(ValueError):
        Sources.configured(["searxng"], 0, 0)
    monkeypatch.setenv("WECHAT_V3_SEARXNG_URL", "http://192.168.1.2:18790/")
    monkeypatch.setenv("WECHAT_V3_AMAGI_URL", "http://[::1]:18789")
    p = Sources.configured([], 0, 0)
    assert p.amagi and p.channels("web") is p.searxng and p.searxng
    assert Sources.configured(["searxng"], 10, 5).searxng.per_scope == 5


def test_searxng_general_no_redirect_or_forwarded_headers():
    calls = []
    def respond(req):
        calls.append(req)
        assert req.method == "GET" and req.url.path == "/search"
        assert not {"cookie", "authorization", "x-api-key"}.intersection(req.headers)
        assert dict(req.url.params) == {"q": "鸟 & 花", "format": "json", "categories": "general"}
        if len(calls) == 1:
            return httpx.Response(302, headers={"Location": "http://10.1.2.3/private", "Set-Cookie": "x=y"})
        return httpx.Response(200, json={"results": [
            {"url": "https://birds.example/article", "title": "花鸟", "content": "花鸟介绍"},
            {"url": "http://127.0.0.1/", "title": "no"},
        ]})
    source = SearXNG("http://10.3.2.1:18790", transport=httpx.MockTransport(respond))
    assert not source.search("鸟 & 花", "", 2).pages and len(calls) == 1
    assert [p.text for p in source.search("鸟 & 花", "", 2).pages] == ["花鸟介绍"]


@pytest.mark.parametrize("fake", [False, True])
def test_search_supplements_only_after_actual_decode(gallery, fake):
    gallery.app.set_video(ROOM, enabled=True, max_images=1)
    calls = []
    def local(req):
        calls.append(req)
        assert req.url.params["categories"] == "images" and "authorization" not in req.headers
        return httpx.Response(200, json={"results": [
            {"title": "摄影", "url": "https://gallery.example/a", "img_src": "https://photos.example/one"},
            {"img_src": "http://127.0.0.1/secret"},
        ]})

    def media(req):
        assert req.headers["host"] == "photos.example" and req.url.host == "93.184.216.34" and "authorization" not in req.headers
        if fake and req.url.path == "/one":
            return httpx.Response(200, headers={"content-type": "text/html"}, stream=NotAnImage())
        return httpx.Response(200, content=decorated("PNG"), headers={"content-type": "image/png"})
    paid = image_port(gallery, media, {"images": ["https://photos.example/two"], "results": []})
    gallery.web.ports = replace(gallery.web.ports, searxng=SearXNG(SERVER, transport=httpx.MockTransport(local)))
    gallery.model.replies = [SEARCH, approved(gallery, (0,), call="find"), ""]
    rid = run(gallery, "搜张猫照片发来")
    reply = result(gallery.model.calls[1], "find")
    assert [a["provider"] for a in reply["attempts"]] == ["searxng"] + (["tavily"] if fake else [])
    assert len(calls) == 1 and len(paid) == int(fake)
    assert len(ledger(gallery, rid)) == 1 and reply["assets"][0]["converted"]
    assert deliver(gallery).kind == "image"


@pytest.mark.parametrize("text", ["看过了么 " + BV, "我聊了很多" * 50 + CMD, "请转发 " + CMD,
                                  "@别人 " + CMD, "复制打开抖音 " + CMD + " @小明", "##sk-synthetic##"])
def test_only_standalone_shares(text):
    assert not standalone(text, amagi=True)


def test_bv_is_a_normal_public_bilibili_link_without_sidecar(web):
    web.app.set_web(ROOM, enabled=True, auto=True)
    url = "https://www.bilibili.com/video/" + BV
    web.reader.response = replace(web.reader.response, url=url)
    web.model.replies = ["新版减少了等待时间。"]
    rid = web.app.receive(ROOM, Message("unique", ALICE, BV, web.now[0]))
    assert rid and web.app.work_one(lane="share") == rid
    assert web.reader.calls[0][0] == url and "等待" in deliver(web).text


@pytest.mark.parametrize(("text", "site", "code", "ident"), [
    ("8.94 复制打开抖音 " + CMD, "douyin", CMD, IDENT),
    (CMD, "douyin", CMD, IDENT),
    ("复制打开快手 ##3x9abcd56789##", "kuaishou", "##3x9abcd56789##", "3x9abcd56789"),
])
def test_carrier_is_bound_to_event_and_assets_still_use_public_reader(visual, text, site, code, ident):
    visual.app.set_web(ROOM, enabled=True, auto=True)
    address = "https://media.example/photo.png"
    visual.files[address] = picture()
    calls = []
    def local(req):
        calls.append(req)
        assert req.url.path == f"/{site}/resolve" and json.loads(req.content) == {"code": code}
        return httpx.Response(200, json={"status": "ok", "id": ident, "text": "小猫玩球",
                                         "images": ["http://localhost/private", address]})
    assert not visual.app.receive(ROOM, Message("disabled", ALICE, text, visual.now[0]))
    visual.reader.ports = Sources(amagi=Amagi(SERVER, transport=httpx.MockTransport(local)))
    assert not visual.app.receive(ROOM, Message("other", ALICE, text, visual.now[0], reply_to="disabled"))
    visual.model.replies = [pick(visual), ""]
    rid = visual.app.receive(ROOM, Message("direct", ALICE, text, visual.now[0]))
    assert rid and visual.app.work_one(lane="share") == rid
    assert len(calls) == 1 and not visual.reader.calls
    assert seed(visual)["items"][0]["text"] == "小猫玩球"
    assert [entry[0] for entry in visual.transfers] == [address]
    assert deliver(visual).kind == "image"


def test_signed_note_only_reaches_same_work_on_loopback():
    from wechat_agent.v3.sites import configured
    from wechat_agent.v3.web.reader import Page

    note = "abcdef0123456789abcdef01"
    url = "https://www.xiaohongshu.com/explore/" + note
    sites = configured(["xiaohongshu"])
    route = sites.request(url + "?xsec_token=fixture%3D", event=("group", "event", 1))
    calls = []
    def serve(req):
        calls.append(json.loads(req.content))
        return httpx.Response(200, json={"status": "ok", "id": note, "text": "公开文字 fixture=",
                                         "images": ["https://host.example/fixture="]})
    for origin, current, ident in [(SERVER, None, note), (SERVER, route, "a"*24),
                                   ("http://192.168.1.2", route, note), (SERVER, sites.request(url), note)]:
        adapter = Amagi(origin, transport=httpx.MockTransport(serve))
        assert not adapter.resolve("xiaohongshu", ident, 2, route=current).pages
    adapter = Amagi(SERVER, transport=httpx.MockTransport(serve))
    assert not calls
    assert adapter.supplement(Page("restricted", url), True, route) is None
    result = adapter.resolve("xiaohongshu", note, 2, route=route)
    assert calls == [{"id": note, "xsec_token": "fixture="}]
    assert result.pages and "fixture" not in result.pages[0].text and not result.pages[0].images


def test_kuaishou_redirect_only_sends_resolved_id(web):
    from .test_public_reader import reader

    r = web
    calls = []
    def resolve(req):
        calls.append((req.url.path, json.loads(req.content)))
        return httpx.Response(200, json={"id": "3xabcd123456", "status": "ok", "text": "雨后彩虹"})
    def public(req):
        if req.headers["host"] == "v.kuaishou.com":
            return httpx.Response(302, headers={"Location": "https://www.kuaishou.com/short-video/3xabcd123456"})
        return httpx.Response(200, text="<html><body></body></html>", headers={"content-type": "text/html"})
    r.app.web = reader(public, ports=Sources(amagi=Amagi(SERVER, transport=httpx.MockTransport(resolve))))
    r.app.set_web(ROOM, enabled=True, auto=True)
    rid = r.app.receive(ROOM, Message("ks", ALICE, "https://v.kuaishou.com/demo", r.now[0]))
    r.model.replies = ["雨后彩虹。"]
    assert rid and r.app.work_one(lane="share") == rid
    assert calls == [("/kuaishou/resolve", {"id": "3xabcd123456"})]
    assert seed(r)["items"][0]["text"] == "雨后彩虹"


def test_douyin_resolved_id_can_use_existing_public_reader(web):
    web.app.set_web(ROOM, enabled=True, auto=True)
    web.reader.ports = Sources(amagi=Amagi(SERVER, transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"status": "id_only", "id": IDENT}))))
    link = "https://www.douyin.com/video/" + IDENT
    web.reader.response = replace(web.reader.response, url=link)
    web.model.replies = ["新版减少了等待时间。"]
    rid = web.app.receive(ROOM, Message("id", ALICE, CMD, web.now[0]))
    assert rid and web.app.work_one(lane="share") == rid
    assert web.reader.calls[0][0] == link
    assert "等待" in deliver(web).text
