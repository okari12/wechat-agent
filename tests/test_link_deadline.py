"""Regression cases for one deadline shared by read_url, media and final synthesis."""
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import httpx
import pytest

from test_self_nick_suffix_mention import GROUP_ID, _event, _make_runtime
from test_web_search_failure import _make_ctx
from wechat_agent.tools import web
from wechat_agent.types import LLMResponse, ToolCall

X = "https://x.com/demo/status/9696123"
BILI = "https://www.bilibili.com/video/BV1111111111"
XHS = "https://www.xiaohongshu.com/explore/abc"
BODY = "可用的公开正文"
VIDEO = "https://example.org/demo.mp4"


def page(url, **kw):
    if "xiaohongshu" in url:
        stream = {"h264": [{"masterUrl": VIDEO}]}
        note = {"type": "video", "desc": BODY, "video": {"media": {"stream": stream}}}
        state = {"noteData": {"data": {"noteData": note}}}
        return url, "text/html", ("window.__INITIAL_STATE__=" + json.dumps(state) + "</script>").encode()
    if "bilibili" in url:
        body = {"data": {"cid": 1, "duration": 12, "title": BODY, "durl": [{"url": VIDEO}]}}
    else:
        body = {"tweet": {"text": BODY, "media": {"videos": [{"url": VIDEO}]}}}
    return url, "application/json", json.dumps(body).encode()


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    web.clear_url_result_cache()
    context = _make_ctx(tmp_path, provider=Mock())
    context.provider.chat.side_effect = httpx.ReadTimeout("not for users")
    monkeypatch.setattr(web, "_fetch_with_per_hop_ssrf_guard", Mock(side_effect=page))
    yield context
    context.db.close()
    web.clear_url_result_cache()


@pytest.mark.parametrize("url", [X, BILI, XHS])
def test_short_remaining_budget_keeps_text_and_skips_video(ctx, monkeypatch, url):
    download = Mock(return_value=(None, "download_failed"))
    monkeypatch.setattr(web, "_download_video_to_file", download)
    ctx.deadline_monotonic = time.monotonic() + 1.6
    result = web._h_read_url(ctx, {"url": url})
    download.assert_not_called()
    assert result.ok and BODY in result.display_text and "原链接" in result.display_text
    assert "画面" in result.display_text and "not for users" not in result.llm_summary
    assert all(0 < call.kwargs["timeout"] < 1.6 for call in web._fetch_with_per_hop_ssrf_guard.call_args_list)
    assert not result.outbound_media


@pytest.mark.parametrize("url", [X, BILI, XHS])
def test_timed_out_media_returns_post_and_stops_retrying(ctx, monkeypatch, url):
    download = Mock(side_effect=httpx.ReadTimeout("private payload"))
    monkeypatch.setattr(web, "_download_video_to_file", download)
    ctx.deadline_monotonic = time.monotonic() + 12
    result = web._h_read_url(ctx, {"url": url})
    assert result.ok and BODY in result.display_text and "原链接" in result.display_text
    assert "画面" in result.display_text and "private" not in result.llm_summary
    assert download.call_count == 1 and 0 < download.call_args.kwargs["timeout"] < 12
    assert all(0 < call.kwargs["timeout_s"] < 12 for call in ctx.provider.chat.call_args_list)


def test_read_url_only_extracts_frames_and_removes_mp4(ctx, monkeypatch):
    def download(url, media_dir, **kwargs):
        media_dir.mkdir(exist_ok=True, parents=True)
        path = media_dir / "read.mp4"
        path.write_bytes(b"sample")
        return path, ""

    def extract(src, folder, **kwargs):
        frame = folder / "grid.jpg"
        frame.write_bytes(b"grid")
        return frame

    compress = Mock(side_effect=AssertionError("read-only flow must not transcode"))
    ctx.provider.chat.side_effect = None
    ctx.provider.chat.return_value = LLMResponse(content="视频要点")
    ctx.deadline_monotonic = time.monotonic() + 18
    monkeypatch.setattr(web, "_download_video_to_file", download)
    monkeypatch.setattr(web, "_probe_video_meta", lambda _: (10, 640, 480, "h264"))
    monkeypatch.setattr(web, "_extract_video_keyframes_grid", extract)
    monkeypatch.setattr(web, "_compress_video_for_wechat", compress)
    result = web._h_read_url(ctx, {"url": X})
    assert result.ok and "视频要点" in result.llm_summary and result.data["attached_sheets"] == 1
    assert all(item.kind != "video" for item in result.outbound_media)
    assert not list(ctx.config.media_dir.rglob("*.mp4"))
    assert 0 < ctx.provider.chat.call_args.kwargs["timeout_s"] < 18
    compress.assert_not_called()


def test_ordinary_page_timeout_and_recent_share_do_not_lose_text(ctx, monkeypatch):
    page_data = {"url": "https://example.org/", "title": "Title", "content": BODY, "image_urls": []}
    fetch = Mock(return_value=page_data)
    monkeypatch.setattr(web, "fetch_url_text", fetch)
    ctx.deadline_monotonic = time.monotonic() + 8
    result = web._h_read_url(ctx, {"url": page_data["url"]})
    assert result.ok and BODY in result.display_text and "原链接" in result.display_text
    assert 0 < fetch.call_args.kwargs["timeout"] < 8
    web.save_last_share(ctx.db, ctx.scope.scope_id, {"text": BODY, "url": X, "platform": "x"})
    recent = web._h_read_url(ctx, {})
    assert recent.ok and BODY in recent.display_text and "原链接" in recent.display_text
    assert all(0 < call.kwargs["timeout_s"] < 8 for call in ctx.provider.chat.call_args_list)


def test_link_deadline_is_a_wall_clock_bound_for_slow_page_summary(ctx, monkeypatch):
    entry, release, done = threading.Event(), threading.Event(), threading.Event()
    def blocked(**kw):
        entry.set()
        try:
            release.wait(2)
            return LLMResponse(content="迟到的结果")
        finally:
            done.set()

    monkeypatch.setattr(web, "fetch_url_text", lambda url, **kw: {
        "title": "", "url": url, "content": BODY, "image_urls": []})
    ctx.provider.chat.side_effect = blocked
    try:
        ctx.deadline_monotonic = time.monotonic() + 1.4
        result = web._h_read_url(ctx, {"url": "https://example.org/"})
        assert time.monotonic() < ctx.deadline_monotonic
        assert entry.is_set() and result.ok and BODY in result.display_text
    finally:
        release.set()
    assert done.wait(1)


@pytest.mark.parametrize("urge", ["视频解析好了吗？", X, "快点", "帮我解析一下 " + X])
def test_same_sender_during_read_gets_only_one_reply(tmp_path, monkeypatch, urge):
    rt, provider, _ = _make_runtime(tmp_path)
    web.register_web_tools(rt.registry)
    web.clear_url_result_cache()
    entered, resume = threading.Event(), threading.Event()

    def slow_download(*a, **kw):
        entered.set()
        assert resume.wait(3)
        raise httpx.ReadTimeout("slow video")

    def chat(**kwargs):
        if not entered.is_set():
            return LLMResponse(tool_calls=(ToolCall("read", "read_url", {"url": X}),))
        raise httpx.ReadTimeout("slow vision")

    monkeypatch.setattr(web, "_fetch_with_per_hop_ssrf_guard", page)
    monkeypatch.setattr(web, "_download_video_to_file", slow_download)
    monkeypatch.setattr(provider, "chat", chat)
    with rt.db.transaction() as c:
        c.execute("INSERT OR REPLACE INTO group_settings(scope_id,conversation_id,auto_url_summary,updated_at) "
                  "VALUES(?,?,1,1)", ("group:" + GROUP_ID, GROUP_ID))
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                first = pool.submit(rt.handle_event, _event("lead", "帮我解析一下 " + X, mentioned=True))
                assert entered.wait(1)
                next_one = pool.submit(rt.handle_event, _event("again", urge, mentioned=True))
                assert rt.coalescer.wait_for_inflight_waiter(
                    scope_id="group:" + GROUP_ID, sender_id="u1", timeout_s=0.6)
            finally:
                resume.set()
            outcome = first.result(2)
            assert next_one.result(2).reason == "coalesced_into_inflight_turn"
        assert len(outcome.outbound_ids) == 1
        assert BODY in outcome.reply_text and "原链接" in outcome.reply_text and "刚才处理超时" not in outcome.reply_text
        with rt.db.read() as c:
            assert c.execute("SELECT COUNT(*) FROM outbound_commands").fetchone()[0] == 1
    finally:
        rt.drain(2)
        rt.db.close()
        web.clear_url_result_cache()


def test_link_retry_matching_respects_target_speaker_and_room():
    from wechat_agent.core.coalescer import TurnCoalescer

    turns = TurnCoalescer()
    turns.begin_inflight_turn(scope_id="a", sender_id="p", text="帮我解析一下 " + X)
    for scope, user, other in (("a", "p", X + "1"), ("a", "p", "换成英文 " + X),
                               ("b", "p", X), ("a", "q", X), ("a", "p", "谢谢")):
        assert not turns.match_inflight_followup(scope_id=scope, sender_id=user, text=other)


def test_blocked_post_never_becomes_a_partial_checkpoint(ctx, monkeypatch):
    def flagged(*a, **kw):
        return X, "", json.dumps({"tweet": {"text": BODY, "possibly_sensitive": True}}).encode()

    monkeypatch.setattr(web, "_fetch_with_per_hop_ssrf_guard", flagged)
    ctx.deadline_monotonic = time.monotonic() + 1.5
    result = web._h_read_url(ctx, {"url": X})
    assert result.data["nsfw_blocked"] and BODY not in result.display_text
    ctx.provider.chat.assert_not_called()


def test_public_reader_partial_survives_long_url_and_failed_final_model(ctx, monkeypatch):
    from wechat_agent.core.loop import AgentLoop

    url = "https://example.org/redirect?" + ("x" * 800)
    def fetch(url, **kw):
        return {"url": url, "title": "Title", "content": BODY, "image_urls": []}

    monkeypatch.setattr(web, "fetch_url_text", fetch)
    ctx.provider.chat.side_effect = [LLMResponse(tool_calls=(ToolCall("r", "read_url", {"url": url}),)),
                                     httpx.ReadTimeout("vision"), httpx.ReadTimeout("final")]
    loop = AgentLoop(provider=ctx.provider, registry=ctx.registry, db=ctx.db, config=ctx.config)
    message = {"role": "user", "content": "帮忙解读"}
    out = loop.run(scope=ctx.scope, actor=ctx.actor, memory=ctx.memory, messages=[message],
                   instructions="", persisted_user_message=message)
    assert len(out.outbound_items) == 1 and BODY in out.final_text and "原链接" in out.final_text


def test_expired_frame_budget_keeps_text_and_removes_video(ctx, monkeypatch):
    def download(url, media_dir, **kw):
        media_dir.mkdir(exist_ok=True, parents=True)
        temp = media_dir / "preview.mp4"
        temp.write_bytes(b"sample")
        return temp, ""

    monkeypatch.setattr(web, "_download_video_to_file", download)
    monkeypatch.setattr(web, "_probe_video_meta", lambda _: (10, 100, 100, "h264"))
    monkeypatch.setattr(web, "_extract_video_keyframes_grid", Mock(side_effect=TimeoutError()))
    ctx.deadline_monotonic = time.monotonic() + 12
    result = web._h_read_url(ctx, {"url": X})
    assert result.ok and BODY in result.llm_summary and "原链接" in result.llm_summary
    assert not list(ctx.config.media_dir.rglob("*.mp4"))
    assert web.budget.active() is None
