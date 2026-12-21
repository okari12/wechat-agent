"""Known domain names stay in web adapters. A new extractor needs no agent or transport change."""
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from .test_public_reader import BODY, HOST, reader


def test_agent_runner_and_generic_network_stack_do_not_select_specific_sites():
    root = Path(__file__).resolve().parents[2] / "wechat_agent" / "v3"
    identifiers = ("weibo.com", "xiaohongshu.com", "rednote.com", "bilibili.com", "b23.tv", "xhscdn.",
                   "bilivideo.com", "douyin.com", "mp.weixin.qq.com", "bing.com", "duckduckgo.com")
    for path in root.rglob("*.py"):
        if path.is_relative_to(root / "sites"):
            continue
        code = path.read_text("utf8").lower()
        assert not any(v in code for v in identifiers), path.name
    for item in ("execution/loop", "runner", "persistence/runtime", "scheduling/dispatch",
                 "host/turn", "scheduling/jobs", "workspace/session"):
        src = (root / (item+".py")).read_text("utf8")
        assert all(word not in src for word in ("import sites", ".sites import", ".web.reader", ".web.http", "from ..web import"))


def test_trusted_extension_can_add_evidence_but_cannot_change_origin_or_override_a_wall():
    from wechat_agent.v3.sites import Adapter, Registry
    calls = []

    def extension(page, html, **options):
        assert "secret" not in options and "provider" not in options
        calls.append(page.url)
        return replace(page, text=BODY, status="ok")

    def replace_origin(page, html, **options):
        return replace(page, url="https://foreign.example/forged", text="伪造来源")

    raw = "<title>公开页</title>"
    for adapter, expected in [(extension, BODY), (replace_origin, "")]:
        custom = Registry((Adapter(("reading.example",), extract=adapter),))
        app = reader(lambda _: httpx.Response(200, html=raw), sites=custom)
        assert app.read(HOST).text == expected
        assert not app.read("https://reading.example.attacker.example/post").text
        wall = reader(lambda _: httpx.Response(200, html="需要登录"), sites=custom)
        assert wall.read(HOST).status == "login_required"
    assert calls == [HOST]


def test_custom_rule_does_not_propagate_across_redirects():
    from wechat_agent.v3.sites import Adapter, Registry
    seen = []

    def respond(req):
        seen.append(req.headers.get("referer"))
        if req.url.path == "/post":
            return httpx.Response(302, headers={"location": "https://other.example/ok"})
        return httpx.Response(200, text=BODY)

    sites = Registry((Adapter(("reading.example",), referer="https://reading.example/"),))
    page = reader(respond, sites=sites).read(HOST)
    assert page.url == "https://other.example/ok" and seen == ["https://reading.example/", None]
    with pytest.raises(ValueError):
        Registry((Adapter(("reading.example",)), Adapter(("reading.example",))))


def test_no_site_specific_network_call_or_browser_without_explicit_enablement():
    from .test_public_reader import POST, PRODUCT
    from .test_social_sources import VIDEO
    calls, renders = [], []

    def respond(req):
        calls.append(req.headers["host"])
        return httpx.Response(200, html="<title>标题</title>")

    web = reader(respond, render=lambda url, **_: renders.append(url) or BODY, allow_media=True)
    for url in (PRODUCT, POST, VIDEO):
        assert web.read(url, browser=True).status == "partial"
    assert not renders and calls == ["www.xiaohongshu.com", "weibo.com", "www.bilibili.com"]


def test_only_named_adapter_applies_and_browser_requires_a_separate_grant():
    from wechat_agent.v3.sites import configured

    from .test_public_reader import POST, PRODUCT
    from .test_social_sources import VIDEO
    registry = configured(["weibo"])
    with pytest.raises(ValueError):
        configured(["other.module:plugin"])
    with pytest.raises(ValueError):
        configured(["weibo", "weibo"])
    seen = []

    def serve(req):
        seen.append(req.headers["host"])
        return httpx.Response(200, html="<title>公开</title>")

    web = reader(serve, sites=registry, render=lambda *a, **k: BODY)
    assert web.read(POST, browser=True).channel == "browser"
    assert web.read(POST).channel == "http"
    assert web.read(PRODUCT, browser=True).channel == "http"
    assert web.read(VIDEO).channel == "http"
    assert web.read("https://passport.weibo.com/login").status == "login_required"
    restricted = reader(serve, sites=registry, allow_browser=False, render=lambda *a, **k: BODY)
    assert restricted.read(POST, browser=True).channel == "http"
    assert len(seen) == 6


def test_invalid_extractor_output_or_failure_keeps_verified_page():
    from wechat_agent.v3.sites import Adapter, Registry

    def bad(page, raw, **options):
        raise RuntimeError("malformed source")

    for extract in [bad, lambda p, *a, **k: None, lambda p, *a, **k: replace(p, status="new"),
                    lambda p, *a, **k: replace(p, text="x"*6001, images=("file:///invalid",)),
                    lambda p, *a, **k: replace(p, video="file:///invalid", text="错误"),
                    lambda p, *a, **k: replace(p, text="错误", duration=float("inf"))]:
        web = reader(lambda _: httpx.Response(200, text=BODY),
                     sites=Registry((Adapter(("reading.example",), extract=extract),)))
        page = web.read(HOST)
        assert page.text == BODY and not page.images and not page.video


def test_disabled_or_revised_extension_never_reuses_enriched_material(rig):
    from wechat_agent.v3.sites import Adapter, Registry

    from .support import enable_tools
    from .test_shares import ALICE, ROOM, deliver, request
    enable_tools(rig)

    rig.app.grant(ROOM, ALICE, {"links.read"})
    rig.app.set_web(ROOM, enabled=True)
    reads = []

    def serve(req):
        reads.append(req.url.path)
        return httpx.Response(200, text=BODY)

    def extract(page, raw, **options):
        return replace(page, text="扩展中的独有内容")

    for i, version in enumerate([1, 1, 2, None]):
        rules = (Adapter(("reading.example",), extract=extract, revision=version),) if version else ()
        rig.app.web = reader(serve, sites=Registry(rules))
        request(rig, str(i), question="读一下 " + HOST)
        deliver(rig)
        assert ("扩展中的独有内容" in str(rig.model.calls[-1])) == bool(version)
    assert len(reads) == 3 and len(rig.model.calls) == 8


def test_metadata_has_a_fixed_origin_and_cannot_redirect_or_retry_indefinitely():
    from wechat_agent.v3.sites import Adapter, Registry

    observed, results = [], []

    def extract(page, raw, *, media, metadata):
        for address in ["https://api.example.attacker.example/a", "https://api.example/one", "https://api.example/two"]:
            try:
                results.append(metadata(address))
            except ValueError:
                results.append("denied")
        return page

    def serve(req):
        observed.append(req.headers["host"])
        if req.headers["host"] == "api.example":
            return httpx.Response(302, headers={"location": "https://other.example/redirect"})
        return httpx.Response(200, text=BODY)

    web = reader(serve, sites=Registry((Adapter(("reading.example",), extract=extract, api="https://api.example/"),)))
    assert web.read(HOST).text == BODY
    assert observed == ["reading.example", "api.example"] and results == ["denied", {}, "denied"]


def test_no_site_specific_references_in_general_reading_or_video_configuration():
    root = Path(__file__).resolve().parents[2] / "wechat_agent" / "v3"
    for name in ("web/reader", "web/http", "web/media", "media/video", "web/sources", "__main__"):
        src = (root / (name+".py")).read_text("utf8")
        assert all(fragment not in src for fragment in (
            ".sites.social", "bilibili", "xiaohongshu", "weibo", "social_sources",
        )), name


def test_service_accepts_only_installed_sites_and_starts_with_the_exact_selection(monkeypatch, tmp_path, capsys):
    import sys
    from contextlib import nullcontext
    from types import SimpleNamespace

    from wechat_agent.v3 import __main__ as service
    from wechat_agent.v3.sites import configured

    args = ["wechat_agent.v3", "--account", "account", "--peer", "room", "--member", "alice",
            "--device", "device", "--data", str(tmp_path/"isolated"), "--model", "example",
            "--base-url", "https://model.example/"]
    monkeypatch.setenv("WECHAT_V3_ADAPTER_TOKEN", "a"*40)
    opened = []
    monkeypatch.setattr(service, "provider_for", lambda _: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(service, "workers", lambda *args: nullcontext())
    monkeypatch.setattr(service.LocalGateway, "serve_forever", lambda srv, **kw: opened.append(srv.app.web))
    for flags in (["--site", "weibo"], ["--public-browser"], ["--web", "--site", "external.plugin"],
                  ["--web", "--site", "weibo"]+["--site", "weibo"]):
        monkeypatch.setattr(sys, "argv", args+flags)
        with pytest.raises(SystemExit) as error:
            service.main()
        assert error.value.code == 2 and not opened and not (tmp_path/"isolated").exists()
        assert "--site" in capsys.readouterr().err
    for flags in ([], ["--web"], ["--web", "--site", "xiaohongshu", "--site", "weibo", "--public-browser"],
                  ["--web", "--public-browser"], ["--web", "--site", "bilibili", "--public-browser"]):
        monkeypatch.setattr(sys, "argv", args+flags)
        service.main()
    assert opened[0] is None and not opened[1].sites.rules
    assert opened[2].sites == configured(["weibo", "xiaohongshu"]) and opened[2].allow_browser
    assert opened[3].allow_browser and opened[4].allow_browser


def test_extension_duration_metadata_is_bounded_and_unambiguous():
    from wechat_agent.v3.sites import Adapter, Registry
    for profile in (("bad/name", 30), ("label", True), ("a", 0), ("a",1801), ("missing",), "bad"):
        with pytest.raises(ValueError):
            Adapter(("sample.example",), duration=profile)
    one = Adapter(("a.example",), duration=("demo",90))
    assert Registry((one, Adapter(("cdn.example",), duration=("demo",90)))).durations == {"demo":90}
    with pytest.raises(ValueError):
        Registry((one, Adapter(("other.example",), duration=("demo",120))))
