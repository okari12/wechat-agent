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
