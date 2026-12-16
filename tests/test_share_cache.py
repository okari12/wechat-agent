"""Offline checks of shared source reads and isolated delivery files."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
import threading
import time
from unittest.mock import Mock

import pytest

from wechat_agent.storage.db import Database
from wechat_agent.tools import web
from wechat_agent.types import OutboundItem

POST = "https://x.com/example/status/101"
ARTICLE = "https://example.org/article"
WEIBO = "https://weibo.com/1234/Example123"


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    web.clear_url_result_cache()
    db = Database(tmp_path / "db")
    monkeypatch.setattr(web, "_vision_summarize_share",
                        lambda provider, record, focus: ("按问题解读：" + focus, 1))
    yield SimpleNamespace(db=db, scope=SimpleNamespace(scope_id="g", scope_type="group"), provider=Mock(),
                          event_id="", deadline_monotonic=0, raw_args="",
                          config=SimpleNamespace(media_dir=tmp_path, max_video_mb=100, url_cache_ttl_s=3600))
    db.close()
    web.clear_url_result_cache()


def parse(url, media_dir, **options):
    frame = media_dir / "frame.jpg"
    frame.write_bytes(b"frame")
    return "含图文章", (OutboundItem(kind="image", media_file=frame.name),), {
        "text": "含图文章", "url": url, "platform": "x", "image_paths": [str(frame)]}


def auto(ctx, url=POST, **kwargs):
    return web.build_auto_url_reply(url=url, provider=ctx.provider, media_dir=ctx.config.media_dir, **kwargs)


def read(ctx, url=POST, focus=""):
    return web._h_read_url(ctx, {"url": url, "focus": focus})


@pytest.mark.parametrize("first", ["auto", "read"])
def test_inflight_join_has_separate_question_and_delivery(ctx, monkeypatch, first):
    entered, release, duplicate = threading.Event(), threading.Event(), threading.Event()

    def slow(*a, **kw):
        if entered.is_set():
            duplicate.set()
        entered.set()
        assert release.wait(3)
        return parse(*a, **kw)

    resolve = Mock(side_effect=slow)
    monkeypatch.setattr(web, "parse_twitter_rich", resolve)
    with ThreadPoolExecutor(max_workers=2) as pool:
        lead = pool.submit(auto if first == "auto" else read, ctx)
        assert entered.wait(1)
        follower = pool.submit(read, ctx, POST, "问题二")
        try:
            assert not duplicate.wait(0.15)
        finally:
            release.set()
        lead.result()
        result = follower.result()
    assert result.ok and result.data["cache_hit"] and not result.outbound_media
    assert "问题二" in result.llm_summary and resolve.call_count == 1
    assert "问题二" not in str(web.lookup_cached_url_record(POST))


def test_no_access_to_delivery_files_or_mutable_preview_lists(ctx, monkeypatch):
    monkeypatch.setattr(web, "parse_twitter_rich", parse)
    _, sent, original = auto(ctx)
    (ctx.config.media_dir / sent[0].media_file).unlink()
    original["image_paths"].clear()
    cached = web.lookup_cached_url_record(POST)
    assert cached["image_paths"] and Path(cached["image_paths"][0]).read_bytes() == b"frame"
    cached["image_paths"].clear()
    assert web.lookup_cached_url_record(POST)["image_paths"]


@pytest.mark.parametrize("url", [WEIBO, ARTICLE])
@pytest.mark.parametrize("first", ["auto", "read"])
def test_public_and_general_pages_share_one_read_between_entry_points(ctx, monkeypatch, url, first):
    fetch = Mock(return_value="正文")
    monkeypatch.setattr(web, "render_public_share" if url == WEIBO else "summarize_url", fetch)
    if first == "auto":
        assert "正文" in auto(ctx, url)[0]
    assert "正文" in read(ctx, url).llm_summary
    if first == "read":
        assert "正文" in auto(ctx, url)[0]
    assert "正文" in read(ctx, url).llm_summary
    assert fetch.call_count == 1


def test_incomplete_download_cannot_claim_successful_attached_content(ctx, monkeypatch):
    media = (OutboundItem(kind="image", media_file="missing.jpg"),)
    parser = Mock(return_value=("文章附图", media, {"text": "文章附图", "url": POST, "platform": "x"}))
    monkeypatch.setattr(web, "parse_twitter_rich", parser)
    auto(ctx)
    auto(ctx)
    assert parser.call_count == 2


def test_read_only_clip_does_not_replace_transfer_policy(ctx, monkeypatch):
    parser = Mock(side_effect=parse)
    monkeypatch.setattr(web, "parse_twitter_rich", parser)
    assert read(ctx).ok
    assert len(auto(ctx)[1]) == 1 and parser.call_count == 2
    assert auto(ctx)[1] and parser.call_count == 2


def test_wait_respects_budget_without_duplicate_download(ctx, monkeypatch):
    started, release = threading.Event(), threading.Event()

    def slow(*a, **kw):
        started.set()
        assert release.wait(3)
        return parse(*a, **kw)

    parser = Mock(side_effect=slow)
    monkeypatch.setattr(web, "parse_twitter_rich", parser)
    with ThreadPoolExecutor(max_workers=1) as pool:
        owner = pool.submit(auto, ctx)
        try:
            assert started.wait(1)
            ctx.deadline_monotonic = time.monotonic() + 0.4
            result = read(ctx)
            assert time.monotonic() < ctx.deadline_monotonic and result.error == "link_timeout"
            assert parser.call_count == 1
        finally:
            release.set()
        owner.result()
    assert web.lookup_cached_url_record(POST)


def test_cache_size_is_bounded_and_hits_refresh_order(ctx, monkeypatch):
    fetch = Mock(return_value="文章")
    monkeypatch.setattr(web, "summarize_url", fetch)
    for i in range(300):
        auto(ctx, ARTICLE + "/" + str(i))
        auto(ctx, ARTICLE)
    assert len(web._URL_RESULT_CACHE) <= 256
    assert fetch.call_count == 301
    auto(ctx, ARTICLE + "/0")
    assert fetch.call_count == 302


def test_storage_eviction_loses_neither_original_nor_delivery(ctx, monkeypatch):
    from wechat_agent.tools import share_cache
    parser = Mock(side_effect=parse)
    monkeypatch.setattr(web, "parse_twitter_rich", parser)
    monkeypatch.setattr(share_cache, "_MAX_BYTES", 4)
    for _ in range(2):
        _, sent, _ = auto(ctx)
        assert (ctx.config.media_dir / sent[0].media_file).read_bytes() == b"frame"
        assert not list((ctx.config.media_dir / "url_cache").iterdir())
    assert parser.call_count == 2


def test_lost_preview_is_not_a_successful_hit(ctx, monkeypatch):
    parser = Mock(side_effect=parse)
    monkeypatch.setattr(web, "parse_twitter_rich", parser)
    auto(ctx)
    Path(web.lookup_cached_url_record(POST)["image_paths"][0]).unlink()
    assert read(ctx).ok and parser.call_count == 2


def test_clear_fences_the_old_fill(ctx, monkeypatch):
    def invalidated(*a, **kw):
        web.clear_url_result_cache()
        return parse(*a, **kw)
    monkeypatch.setattr(web, "parse_twitter_rich", invalidated)
    assert auto(ctx)[1]
    assert not web.lookup_cached_url_record(POST)


def test_no_partial_files_if_later_materialization_fails(ctx, monkeypatch):
    from wechat_agent.tools import share_cache
    root = ctx.config.media_dir
    ok = root / "ok.jpg"
    ok.write_bytes(b"picture")
    media = (share_cache.Attachment("image", ok), share_cache.Attachment("image", root / "gone.jpg"))
    assert share_cache.materialize(root, media) is None
    assert not list(root.glob("share_*"))


def test_short_link_receives_full_alias_without_guessing_different_post(ctx, monkeypatch):
    short = "https://b23.tv/xyz"
    full = "https://www.bilibili.com/video/BV123456789a"

    def resolved(url, media_dir, **kw):
        return "B站", (), {"url": full, "text": "B站", "platform": "bilibili"}

    parser = Mock(side_effect=resolved)
    monkeypatch.setattr(web, "parse_bilibili_rich", parser)
    auto(ctx, short)
    assert read(ctx, full).data["cache_hit"]
    assert parser.call_count == 1


def test_generic_failures_are_not_held(ctx, monkeypatch):
    fetch = Mock(side_effect=[web._UNAVAILABLE, "好文章"])
    monkeypatch.setattr(web, "summarize_url", fetch)
    assert not read(ctx, ARTICLE).ok
    assert auto(ctx, ARTICLE)[0] == "好文章"
    assert fetch.call_count == 2


def test_different_post_cannot_overwrite_original_cache(ctx, monkeypatch):
    other = "https://www.bilibili.com/video/BV123456789b"
    full = "https://www.bilibili.com/video/BV123456789a"

    def resolved(url, media_dir, **kw):
        return url, (), {"url": full, "text": url, "platform": "bilibili"}

    monkeypatch.setattr(web, "parse_bilibili_rich", resolved)
    auto(ctx, full)
    auto(ctx, other)
    assert auto(ctx, full)[0] == full


def test_zero_ttl_does_not_join_or_consume_prior(ctx, monkeypatch):
    parse_once = Mock(side_effect=parse)
    monkeypatch.setattr(web, "parse_twitter_rich", parse_once)
    auto(ctx)
    ctx.config.url_cache_ttl_s = 0
    assert read(ctx).ok and parse_once.call_count == 2
