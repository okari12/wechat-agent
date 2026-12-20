"""Tests for TwitterAPI.io X user recent media & X Article integration."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import wechat_agent.tools.web as web_mod
from wechat_agent.config import AgentConfig
from wechat_agent.core.tools import ToolContext, ToolRegistry
from wechat_agent.memory.service import ScopedMemory
from wechat_agent.storage.db import Database
from wechat_agent.tools import share_cache
from wechat_agent.tools.share_source import Target
from wechat_agent.types import Actor, Scope

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2dIAAAAASUVORK5CYII="
)


def _png_bytes(color: tuple[int, int, int]) -> bytes:
    return _TINY_PNG


def test_config_loads_twitterapi_io_key_privately() -> None:
    cfg = AgentConfig.from_mapping({"TWITTERAPI_IO_KEY": "sk-test-twitterapi-key"})
    assert cfg.twitterapi_io_key == "sk-test-twitterapi-key"
    assert "sk-test-twitterapi-key" not in repr(cfg)
    assert "twitterapi_io_key" not in cfg.public_settings()


def test_share_source_recognizes_x_user_media_and_excludes_reserved() -> None:
    t1 = Target.parse("https://x.com/SampleCreator/media")
    t2 = Target.parse("https://x.com/samplecreator")
    assert t1 is not None and t2 is not None
    assert t1.identity == "x_user:samplecreator"
    assert t1.cache_key == "x_user:samplecreator"
    assert t1.volatile is True
    assert t1.ttl(3600) == 300.0
    assert t2.identity == "x_user:samplecreator"

    reserved = Target.parse("https://x.com/home")
    assert reserved is not None
    assert not reserved.identity.startswith("x_user:")


def test_read_url_x_user_media_via_twitterapi_io_downloads_images_and_skips_nsfw(
    tmp_path: Path, monkeypatch: Any
) -> None:
    share_cache.clear()
    fake_api_payload = {
        "status": "success",
        "data": {
            "tweets": [
                {
                    "id": "1001",
                    "text": "今天的风景摄影作品",
                    "author": {"name": "PhotoCreator", "userName": "photocreator"},
                    "media": [
                        {"type": "photo", "media_url_https": "https://pbs.twimg.com/media/pic1.jpg"},
                        {"type": "photo", "media_url_https": "https://pbs.twimg.com/media/pic2.jpg"},
                    ],
                },
                {
                    "id": "1002",
                    "text": "露骨色情内容测试",
                    "possiblySensitive": True,
                    "author": {"name": "PhotoCreator", "userName": "photocreator"},
                    "media": [
                        {"type": "photo", "media_url_https": "https://pbs.twimg.com/media/blocked.jpg"},
                    ],
                },
            ]
        },
    }

    calls: list[tuple[str, dict[str, str], str]] = []

    def fake_api(path: str, params: dict[str, str], api_key: str) -> dict[str, Any] | None:
        calls.append((path, dict(params), api_key))
        return fake_api_payload

    downloaded_urls: list[str] = []

    def fake_img(url: str, **kwargs: Any) -> bytes | None:
        downloaded_urls.append(url)
        return _png_bytes((20, 120, 200))

    monkeypatch.setattr(web_mod, "_fetch_twitterapi_io_json", fake_api)
    monkeypatch.setattr(web_mod, "_share_image", fake_img)

    cfg = AgentConfig(data_dir=tmp_path / "data", twitterapi_io_key="key-demo")
    db = Database(cfg.db_path)
    scope = Scope("group", "group:g1@chatroom", "g1@chatroom", display_name="测试群")
    actor = Actor("user", "u1", "MemberA")

    class _DummyProvider:
        def chat(self, **kwargs: Any) -> Any:
            raise AssertionError("x_user path should not call vision summary LLM")

    ctx = ToolContext(
        scope=scope,
        actor=actor,
        memory=ScopedMemory(db, scope),
        db=db,
        registry=ToolRegistry(),
        source="llm",
        config=cfg,
        provider=_DummyProvider(),
    )
    res = web_mod._h_url_summary(ctx, {"url": "https://x.com/photocreator/media"})
    assert res.ok
    assert calls == [("/twitter/user/last_tweets", {"userName": "photocreator", "includeReplies": "false"}, "key-demo")]
    assert downloaded_urls == [
        "https://pbs.twimg.com/media/pic1.jpg",
        "https://pbs.twimg.com/media/pic2.jpg",
    ]
    assert len(res.outbound_media) == 2
    assert all(m.kind == "image" for m in res.outbound_media)
    assert "PhotoCreator" in res.display_text
    assert "跳过 1 条敏感推文" in res.display_text
    assert res.data["source"] == "x_user_media"

    # Second call within TTL hits cache and still materializes outbound images.
    res2 = web_mod._h_url_summary(ctx, {"url": "https://x.com/photocreator/media"})
    assert res2.ok
    assert len(calls) == 1
    assert res2.data["cache_hit"] is True
    assert len(res2.outbound_media) == 2
    db.close()


def test_parse_twitter_article_falls_back_to_twitterapi_io(tmp_path: Path, monkeypatch: Any) -> None:
    def fail_fx(url: str, **kwargs: Any) -> tuple[str, str, bytes]:
        raise OSError("fxtwitter 404")

    def fake_api(path: str, params: dict[str, str], api_key: str) -> dict[str, Any] | None:
        assert path == "/twitter/article"
        assert params == {"tweet_id": "2124634870681063424"}
        assert api_key == "key-art"
        return {
            "status": "success",
            "article": {
                "title": "Future of AI Systems",
                "author": {"name": "Research Lead", "userName": "researchlead"},
                "contents": [
                    {"text": "Paragraph one on verification."},
                    {"text": "Paragraph two on engineering judgment."},
                ],
            },
        }

    monkeypatch.setattr(web_mod, "_fetch_with_per_hop_ssrf_guard", fail_fx)
    monkeypatch.setattr(web_mod, "_fetch_twitterapi_io_json", fake_api)

    res = web_mod.parse_twitter_rich(
        "https://x.com/i/article/2124634870681063424",
        tmp_path,
        twitterapi_io_key="key-art",
    )
    assert res is not None
    text, media, rec = res
    assert "Future of AI Systems" in text
    assert "Paragraph one on verification." in text
    assert media == ()
    assert rec["platform"] == "x"


def test_x_user_media_paginates_cursor_and_does_not_block_on_possibly_sensitive_flag(
    tmp_path: Path, monkeypatch: Any
) -> None:
    pages = {
        "": {
            "status": "success",
            "has_next_page": True,
            "next_cursor": "CUR_2",
            "data": {
                "tweets": [
                    {
                        "id": "2001",
                        "text": "普通街拍日常",
                        "possiblySensitive": True,
                        "author": {"name": "ArtistX", "userName": "artistx"},
                        "media": [{"type": "photo", "media_url_https": "https://pbs.twimg.com/media/p1.jpg"}],
                    },
                    {
                        "id": "2002",
                        "text": "纯文字水一条",
                        "author": {"name": "ArtistX", "userName": "artistx"},
                    },
                ]
            },
        },
        "CUR_2": {
            "status": "success",
            "has_next_page": False,
            "next_cursor": "",
            "data": {
                "tweets": [
                    {
                        "id": "2003",
                        "text": "第二页插画",
                        "author": {"name": "ArtistX", "userName": "artistx"},
                        "media": [
                            {"type": "photo", "media_url_https": "https://pbs.twimg.com/media/p2.jpg"},
                            {"type": "photo", "media_url_https": "https://pbs.twimg.com/media/p3.jpg"},
                        ],
                    }
                ]
            },
        },
    }
    seen_cursors: list[str] = []

    def fake_api(path: str, params: dict[str, str], api_key: str) -> dict[str, Any] | None:
        cur = params.get("cursor", "")
        seen_cursors.append(cur)
        return pages.get(cur)

    monkeypatch.setattr(web_mod, "_fetch_twitterapi_io_json", fake_api)
    monkeypatch.setattr(web_mod, "_share_image", lambda u, **kw: _png_bytes((1, 2, 3)))

    res = web_mod.parse_twitter_rich(
        "https://x.com/artistx/media",
        tmp_path,
        twitterapi_io_key="key-page",
    )
    assert res is not None
    text, media, rec = res
    assert seen_cursors == ["", "CUR_2"]
    assert len(media) == 3
    assert "3 张原图" in text
    assert rec["platform"] == "x_user"


def test_fetch_twitterapi_io_json_retries_after_429(monkeypatch: Any) -> None:
    class _Resp:
        def __init__(self, status_code: int, payload: dict[str, Any], headers: dict[str, str] | None = None):
            self.status_code = status_code
            self._payload = payload
            self.headers = headers or {}

        def json(self) -> dict[str, Any]:
            return self._payload

    responses = [
        _Resp(429, {"error": "Too Many Requests"}),
        _Resp(200, {"status": "success", "data": {"tweets": []}}),
    ]
    sleeps: list[float] = []

    class _Client:
        def __enter__(self) -> "_Client":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def get(self, url: str, **kwargs: Any) -> _Resp:
            return responses.pop(0)

    monkeypatch.setattr(web_mod, "_make_http_client", lambda **kw: _Client())
    monkeypatch.setattr(web_mod.time, "sleep", lambda s: sleeps.append(s))

    data = web_mod._fetch_twitterapi_io_json("/twitter/user/last_tweets", {"userName": "demo"}, "key-429")
    assert data == {"status": "success", "data": {"tweets": []}}
    assert len(sleeps) == 1 and sleeps[0] >= 5.0


def test_read_url_x_user_media_delivers_video_inside_budget(tmp_path: Path, monkeypatch: Any) -> None:
    share_cache.clear()
    fake_payload = {
        "status": "success",
        "data": {
            "tweets": [
                {
                    "id": "3001",
                    "text": "最新短视频",
                    "author": {"name": "ClipCreator", "userName": "clipcreator"},
                    "extendedEntities": {
                        "media": [
                            {
                                "type": "video",
                                "media_url_https": "https://pbs.twimg.com/thumb/v1.jpg",
                                "video_info": {
                                    "duration_millis": 9500,
                                    "variants": [
                                        {
                                            "bitrate": 832000,
                                            "content_type": "video/mp4",
                                            "url": "https://video.twimg.com/clip1.mp4",
                                        }
                                    ],
                                },
                            }
                        ]
                    },
                },
                {
                    "id": "3002",
                    "text": "配图一条",
                    "author": {"name": "ClipCreator", "userName": "clipcreator"},
                    "media": [{"type": "photo", "media_url_https": "https://pbs.twimg.com/media/p1.jpg"}],
                },
            ]
        },
    }

    def fake_video(url: str, media_dir: Path, **kw: Any) -> tuple[Path, str]:
        media_dir.mkdir(parents=True, exist_ok=True)
        p = media_dir / "xuservid_demo.mp4"
        p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 1024)
        return p, ""

    monkeypatch.setattr(web_mod, "_fetch_twitterapi_io_json", lambda *a, **kw: fake_payload)
    monkeypatch.setattr(web_mod, "_share_image", lambda u, **kw: _png_bytes((9, 9, 9)))
    monkeypatch.setattr(web_mod, "_share_video", fake_video)
    monkeypatch.setattr(web_mod, "_probe_video_meta", lambda vp: (9.5, 720, 1280, "h264"))

    cfg = AgentConfig(data_dir=tmp_path / "data", twitterapi_io_key="key-vid")
    db = Database(cfg.db_path)
    scope = Scope("group", "group:g2@chatroom", "g2@chatroom", display_name="测试群")
    actor = Actor("user", "u1", "MemberA")

    class _DummyProvider:
        def chat(self, **kwargs: Any) -> Any:
            raise AssertionError("x_user path should not call vision summary LLM")

    ctx = ToolContext(
        scope=scope,
        actor=actor,
        memory=ScopedMemory(db, scope),
        db=db,
        registry=ToolRegistry(),
        source="llm",
        config=cfg,
        provider=_DummyProvider(),
    )
    res = web_mod._h_url_summary(ctx, {"url": "https://x.com/clipcreator/media"})
    assert res.ok
    kinds = [m.kind for m in res.outbound_media]
    assert "image" in kinds
    assert "video" in kinds
    assert "1 张原图" in res.display_text
    assert "1 段视频" in res.display_text
    db.close()


def test_x_search_url_and_site_x_web_search_use_twitterapi_io(tmp_path: Path, monkeypatch: Any) -> None:
    share_cache.clear()
    seen_calls: list[tuple[str, dict[str, str], str]] = []

    def fake_api(path: str, params: dict[str, str], api_key: str) -> dict[str, Any] | None:
        seen_calls.append((path, dict(params), api_key))
        return {
            "tweets": [
                {
                    "id": "9001",
                    "text": "关于测试话题的最新讨论内容",
                    "url": "https://x.com/demo_reporter/status/9001",
                    "likeCount": 42,
                    "retweetCount": 7,
                    "author": {"name": "Demo Reporter", "userName": "demo_reporter"},
                }
            ]
        }

    monkeypatch.setattr(web_mod, "_fetch_twitterapi_io_json", fake_api)

    # 1. Target.parse recognizes x.com/search?q=... as volatile x_search identity
    t = Target.parse("https://x.com/search?q=%E6%B5%8B%E8%AF%95%E8%AF%9D%E9%A2%98&f=live")
    assert t is not None
    assert t.identity.startswith("x_search:")
    assert t.volatile is True
    assert t.ttl(3600) == 300.0

    # 2. read_url("https://x.com/search?q=...") uses /twitter/tweet/advanced_search
    res = web_mod.parse_twitter_rich(
        "https://x.com/search?q=%E6%B5%8B%E8%AF%95%E8%AF%9D%E9%A2%98&f=live",
        tmp_path,
        twitterapi_io_key="key-search",
    )
    assert res is not None
    text, media, rec = res
    assert media == ()
    assert rec["platform"] == "x_search"
    assert "关于测试话题的最新讨论内容" in text
    assert seen_calls[-1] == (
        "/twitter/tweet/advanced_search",
        {"query": "测试话题", "queryType": "Latest"},
        "key-search",
    )

    # 3. _search_web_with_fallback prioritizes twitterapi_io for site:x.com queries
    fb = web_mod._search_web_with_fallback(
        'site:x.com "测试话题" 近期 推文',
        max_results=5,
        tavily_key="tvly-unused",
        twitterapi_io_key="key-search",
    )
    assert fb["ok"] is True
    assert fb["provider"] == "twitterapi_io"
    assert fb["providers_tried"] == ["twitterapi_io"]
    assert fb["snippets"][0]["url"] == "https://x.com/demo_reporter/status/9001"
    assert seen_calls[-1] == (
        "/twitter/tweet/advanced_search",
        {"query": '"测试话题"', "queryType": "Latest"},
        "key-search",
    )

    # 4. Compound Chinese filler phrases ("近期热门推文") & 3+ tokens relax to primary + OR group,
    #    and Chinese X-search intent ("在X上搜索 ... 最新推文") also routes to twitterapi_io.
    assert web_mod._extract_x_site_search_query("site:x.com 测试人物 近期热门推文 某大学 某热梗") == "测试人物 (某大学 OR 某热梗)"
    assert web_mod._extract_x_site_search_query("在X上搜索 测试人物 最新推文") == "测试人物"
    assert web_mod._extract_x_site_search_query("site:x.com 某话题 某人物 聊天截图 filter:images") == "某话题 (某人物 OR 聊天截图) filter:images"


def test_x_search_attaches_tweet_screenshots_directly_without_inner_llm(tmp_path: Path, monkeypatch: Any) -> None:
    share_cache.clear()
    fake_search = {
        "tweets": [
            {
                "id": "9101",
                "text": "最新群聊截图整理如下",
                "url": "https://x.com/demo_news/status/9101",
                "likeCount": 88,
                "retweetCount": 12,
                "author": {"name": "Demo News", "userName": "demo_news"},
                "extendedEntities": {
                    "media": [
                        {"type": "photo", "media_url_https": "https://pbs.twimg.com/media/shot1.jpg"},
                        {"type": "photo", "media_url_https": "https://pbs.twimg.com/media/shot2.jpg"},
                    ]
                },
            }
        ]
    }
    monkeypatch.setattr(web_mod, "_fetch_twitterapi_io_json", lambda *a, **kw: fake_search)
    monkeypatch.setattr(web_mod, "_share_image", lambda u, **kw: _png_bytes((10, 20, 30)))

    # 1. read_url("https://x.com/search?q=...") directly attaches photos
    res_url = web_mod.parse_twitter_rich(
        "https://x.com/search?q=%E6%B5%8B%E8%AF%95%E6%88%AA%E5%9B%BE&f=live",
        tmp_path,
        twitterapi_io_key="key-shot",
    )
    assert res_url is not None
    txt, media, rec = res_url
    assert len(media) == 2
    assert all(m.kind == "image" for m in media)
    assert "已附带 2 张相关推文原图" in txt
    assert rec["platform"] == "x_search"

    # 2. _h_web_search with screenshot intent attaches photos and skips inner LLM summary
    cfg = AgentConfig(data_dir=tmp_path / "data", twitterapi_io_key="key-shot")
    db = Database(cfg.db_path)
    scope = Scope("group", "group:g3@chatroom", "g3@chatroom", display_name="测试群")
    actor = Actor("user", "u1", "MemberA")

    class _NoInnerLLM:
        def chat(self, **kwargs: Any) -> Any:
            raise AssertionError("twitterapi_io web_search should not call redundant inner LLM summary")

    ctx = ToolContext(
        scope=scope,
        actor=actor,
        memory=ScopedMemory(db, scope),
        db=db,
        registry=ToolRegistry(),
        source="llm",
        config=cfg,
        provider=_NoInnerLLM(),
    )
    res_ws = web_mod._h_web_search(ctx, {"query": "site:x.com 测试话题 聊天截图 filter:images"})
    assert res_ws.ok is True
    assert res_ws.data["provider"] == "twitterapi_io"
    assert res_ws.data["media_count"] == 2
    assert len(res_ws.outbound_media) == 2
    assert "已获取 2 张相关推文原图" in res_ws.display_text
    db.close()


def test_opt_in_x_search_keeps_explicit_keys_on_their_original_host(tmp_path: Path, monkeypatch: Any) -> None:
    import httpx

    calls = []

    def respond(req: httpx.Request) -> httpx.Response:
        calls.append((req.url.host, req.url.path, req.headers["X-API-Key"], req.url.params["queryType"]))
        if req.url.host == "api.twitterapi.io":
            return httpx.Response(410, json={"code": "service_discontinued"})
        return httpx.Response(200, json={"tweets": [
            {"id": "42", "text": "离线测试内容", "author": {"userName": "alice"}},
        ]})

    def client(**kwargs: Any) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(web_mod, "_make_http_client", client)
    monkeypatch.setenv("TWITTERAPI_IO_KEY", "legacy")
    monkeypatch.setenv("BLIPBIRD_API_KEY", "another-instance")
    cfg = AgentConfig.from_mapping({
        "AGENT_X_PROVIDER": "blipbird", "BLIPBIRD_API_KEY": "separate", "TWITTERAPI_IO_KEY": "old",
    })
    assert "separate" not in repr(cfg) + repr(cfg.public_settings()) + repr(cfg.x_read_key)
    url = "https://x.com/search?q=example&f=live"
    result = web_mod.parse_twitter_rich(url, tmp_path, twitterapi_io_key=cfg.x_read_key)
    assert result is not None and "离线测试内容" in result[0]
    web_mod.parse_twitter_rich(url, tmp_path, twitterapi_io_key="explicit")
    missing = AgentConfig.from_mapping({"AGENT_X_PROVIDER": "blipbird", "TWITTERAPI_IO_KEY": "old"})
    assert web_mod.parse_twitter_rich(url, tmp_path, twitterapi_io_key=missing.x_read_key) is None
    assert calls == [
        ("api.blipbird.com", "/twitter/tweet/advanced_search", "separate", "Latest"),
        ("api.twitterapi.io", "/twitter/tweet/advanced_search", "explicit", "Latest"),
    ]


def test_site_x_search_reports_selected_provider(monkeypatch: Any) -> None:
    cfg = AgentConfig.from_mapping({"AGENT_X_PROVIDER": "blipbird", "BLIPBIRD_API_KEY": "local"})
    monkeypatch.setattr(web_mod, "_fetch_twitterapi_io_json", lambda *args: {
        "tweets": [{"id": "42", "text": "示例内容", "author": {"userName": "alice"}}],
    })
    result = web_mod._search_web_with_fallback("site:x.com example", twitterapi_io_key=cfg.x_read_key)
    assert result["provider"] == "blipbird"
    assert result["providers_tried"] == ["blipbird"]
