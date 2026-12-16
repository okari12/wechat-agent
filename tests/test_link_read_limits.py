"""Offline contracts for independently adjustable read and transfer budgets."""
from types import SimpleNamespace
from unittest.mock import Mock
import time

import pytest

from wechat_agent.config import AgentConfig
from wechat_agent.core.video_limits import video_settings
from wechat_agent.storage.db import Database
from wechat_agent.tools import link_budget, web

READ = {"download_mb": 42, "duration_s": 320, "timeout_s": 12}


@pytest.fixture
def ctx(tmp_path):
    cfg = AgentConfig(data_dir=tmp_path, max_video_mb=110)
    db = Database(cfg.db_path)
    web.clear_url_result_cache()
    yield SimpleNamespace(db=db, config=cfg, scope=SimpleNamespace(scope_id="group:s0", scope_type="group"),
                          deadline_monotonic=0, provider=Mock(), event_id="", raw_args="")
    db.close()
    web.clear_url_result_cache()


def settings(ctx, **args):
    with ctx.db.transaction() as conn:
        return video_settings(conn, ctx.config, args)


def test_two_sets_are_atomic_and_legacy_writer_preserves_read_limits(ctx):
    old = settings(ctx)
    extended = settings(ctx, with_read=True)
    assert not extended["read_overridden"]
    assert extended["read_limits"] == {"download_mb": 30, "duration_s": 180, "timeout_s": 0}
    transfer = dict(old["limits"], max_video_mb=75)
    current = settings(ctx, with_read=True, limits=transfer, read_limits=READ)
    assert current["overridden"] and current["read_overridden"] and current["read_limits"] == READ
    assert settings(ctx) == {"overridden": True, "limits": transfer}
    with pytest.raises(ValueError):
        settings(ctx, with_read=True, limits=old["limits"], read_limits=dict(READ, duration_s=-1))
    assert settings(ctx, with_read=True) == current
    assert settings(ctx, reset=True) == old
    assert settings(ctx, with_read=True)["read_limits"] == READ
    assert settings(ctx, reset=True, with_read=True) == extended


@pytest.mark.parametrize("bad", [
    {}, {"download_mb": 3}, dict(READ, timeout_s=True), dict(READ, duration_s=1801),
    dict(READ, download_mb=101), dict(READ, download_mb=-1), dict(READ, duration_s=0),
    dict(READ, timeout_s=121), dict(READ, field=2),
])
def test_invalid_settings_cannot_apply(ctx, bad):
    old = settings(ctx)
    with pytest.raises(ValueError):
        settings(ctx, with_read=True, limits=old["limits"], read_limits=bad)
    assert settings(ctx) == old


@pytest.mark.parametrize("host,parser,duration", [
    ("x.com", "parse_twitter_rich", "max_video_duration_s"),
    ("bilibili.com", "parse_bilibili_rich", "max_duration_s"),
    ("xiaohongshu.com", "parse_xiaohongshu_rich", "max_video_duration_s")
])
def test_active_read_uses_hot_settings_and_respects_turn_deadline(ctx, monkeypatch, host, parser, duration):
    seen = []

    def parse(url, media_dir, **kw):
        seen.append((kw["max_video_bytes"], kw[duration], link_budget.active().remaining()))
        return "原文", (), {"url": url, "text": "原文", "platform": "x"}

    monkeypatch.setattr(web, parser, parse)
    monkeypatch.setattr(web, "_vision_summarize_share", lambda *a, **kw: ("内容", 0))
    transfer = settings(ctx)["limits"]
    def read(i):
        return web._h_read_url(ctx, {"url": f"https://{host}/article/{i}"})

    assert read(1).ok
    assert seen[0][:2] == (30 * 1024 * 1024, 180)
    settings(ctx, with_read=True, limits=transfer, read_limits=READ)
    assert read(2).ok and seen[1][:2] == (42 * 1024 * 1024, 320)
    assert 0 < seen[1][2] <= 12
    settings(ctx, with_read=True, limits=transfer, read_limits=dict(READ, download_mb=0))
    ctx.deadline_monotonic = time.monotonic() + 5
    assert read(3).ok and seen[2][0] == 0 and 0 < seen[2][2] < 5
    assert settings(ctx)["limits"] == transfer


def test_old_database_and_corrupt_override_use_safe_fallback(ctx):
    with ctx.db.transaction() as conn:
        conn.execute("INSERT INTO kv_state VALUES('settings:link_read_limits', 'bad', 1)")
    assert settings(ctx, with_read=True)["read_limits"]["download_mb"] == 30


@pytest.mark.parametrize("site", ["X", "XHS", "BILI"])
def test_disabled_download_keeps_text_but_not_empty_frame_cache(ctx, monkeypatch, site):
    import test_link_deadline as sample

    target = getattr(sample, site)
    transfer = settings(ctx)["limits"]
    disabled = dict(READ, download_mb=0)
    settings(ctx, with_read=True, limits=transfer, read_limits=disabled)
    monkeypatch.setattr(web, "_fetch_with_per_hop_ssrf_guard", sample.page)
    loader = Mock(return_value=(None, "too_large"))
    monkeypatch.setattr(web, "_download_video_to_file", loader)
    monkeypatch.setattr(web, "_vision_summarize_share", lambda *a, **kw: ("文章摘要", 0))
    result = web._h_read_url(ctx, {"url": target})
    assert result.ok and "文章摘要" in result.llm_summary
    loader.assert_not_called()
    assert result.data.get("source") == "social_post"
    assert result.data["partial"] and result.data["missing"] == ["video_frames"]
    assert result.data["reason"] == "video_disabled" and "text" in result.data["available"]
    assert web.lookup_cached_url_record(target) is None
    settings(ctx, with_read=True, limits=transfer, read_limits=READ)
    again = web._h_read_url(ctx, {"url": target})
    assert again.ok and loader.called and again.data["reason"] == "video_unavailable"


def test_public_renderer_gets_shorter_control_panel_timeout(ctx, monkeypatch):
    settings(ctx, with_read=True, limits=settings(ctx)["limits"], read_limits=READ)
    render = Mock(return_value="微博正文")
    monkeypatch.setattr(web, "render_public_share", render)
    result = web._h_read_url(ctx, {"url": "https://weibo.com/1234/Example123"})
    assert result.ok and 0 < render.call_args.kwargs["timeout"] <= 12
