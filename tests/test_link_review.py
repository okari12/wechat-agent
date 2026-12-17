"""Content review runs on public material only, before transfer, caching and follow-ups."""
from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from test_share_reader import OTHER, WEIBO, add, ctx
from wechat_agent.core.links import ShareCard
from wechat_agent.tools import web
from wechat_agent.types import LLMResponse

TOPICS = "中国政治"
ALLOW = '{"action":"allow","category":"safe","reason":"clear","source":"unknown"}'
DENY = '{"action":"skip","category":"cn_politics","reason":"political_event","source":"text"}'
UNKNOWN = '{"action":"unknown","category":"unknown","reason":"insufficient_evidence","source":"unknown"}'


def transfer(ctx, url=OTHER, **kw):
    return web.build_auto_url_reply(
        provider=ctx.provider, media_dir=ctx.config.media_dir, url=url,
        db=ctx.db, scope_id=ctx.scope.scope_id, review_topics=TOPICS, **kw,
    )


def post(monkeypatch, text, **fields):
    payload = {"tweet": {"text": text, **fields}}
    fetch = Mock(return_value=(OTHER, "application/json", json.dumps(payload).encode()))
    monkeypatch.setattr(web, "_fetch_with_per_hop_ssrf_guard", fetch)
    return fetch


@pytest.mark.parametrize("text", [
    "镜头调教恰到好处，结尾是全片的高潮", "视频中出现了一个有码率选项的窗口",
    "车厂对底盘的调教", "中出场的选手穿着泳衣", "从广州到北京的写真路线",
    "SaaS 个性服务", "成人泳装与内衣穿搭", "nude lipstick color matching",
])
def test_everyday_language_is_not_porn(text):
    assert not web._is_nsfw_social_content(text=text)


@pytest.mark.parametrize("text", [
    "中国政治时评", "中共中央政治局会议", "全國兩會代表討論政府工作報告",
    "习\u200b近 平的讲话", "President Xi Jinping addresses the party congress",
    "内地政局分析", "台湾独立政治争议", "未成年人的性感私房照", "初中生擦边图",
    "裸照交易", "未满18岁色情视频", "约炮群", "explicit porn",
])
def test_hard_blocks_stop_before_downloading_or_asking_the_model(ctx, monkeypatch, text):
    fetch = post(monkeypatch, text, media={"photos": [{"url": "https://example.org/p.jpg"}]})
    download = Mock(side_effect=AssertionError("no photo"))
    monkeypatch.setattr(web, "_download_image_bytes", download)
    notice, files, rec = transfer(ctx)
    assert rec and rec["nsfw_blocked"] and not files and text not in notice and text not in str(rec)
    assert "政治" not in notice and "成人" not in notice
    assert transfer(ctx)[0] == notice
    assert fetch.call_count == 1
    download.assert_not_called()
    ctx.provider.chat.assert_not_called()


def test_flagged_caption_can_pass_review_but_not_when_quoted_subject_is_restricted(ctx, monkeypatch):
    ctx.provider.chat.return_value = LLMResponse(content=ALLOW)
    post(monkeypatch, "泳装写真，轻度暧昧", possibly_sensitive=True)
    text, _, record = transfer(ctx)
    assert "泳装写真" in text and not record.get("nsfw_blocked")
    assert transfer(ctx)[0] == text
    assert ctx.provider.chat.call_count == 1
    web.clear_url_result_cache()
    post(monkeypatch, "看看下面", quote={"text": "中国共产党全国代表大会"})
    assert transfer(ctx)[2]["nsfw_blocked"]
    assert ctx.provider.chat.call_count == 1


@pytest.mark.parametrize("verdict", [DENY, UNKNOWN, "SKIP", "ALLOW", "ALLOW and SKIP", "", TimeoutError()])
def test_model_denial_or_outage_never_publishes_or_caches_raw_text(ctx, monkeypatch, verdict):
    body = "一段没有明显标记的外部原文"
    fetch = post(monkeypatch, body)
    ctx.provider.chat.side_effect = [verdict if isinstance(verdict, Exception) else LLMResponse(content=verdict),
                                     LLMResponse(content=ALLOW)]
    text, files, rec = transfer(ctx)
    assert text and not files and body not in text and body not in str(rec)
    assert not web.lookup_cached_url_record(OTHER)
    if verdict == DENY:
        assert transfer(ctx)[0] == text and fetch.call_count == 1
    else:
        assert body in transfer(ctx)[0] and fetch.call_count == 2


def test_policy_change_cannot_use_old_verdict_or_cached_images(ctx, monkeypatch):
    post(monkeypatch, "今天的私房照")
    web.remember_blocked_url(ctx.db, "g", OTHER, "x")
    ctx.provider.chat.return_value = LLMResponse(content=ALLOW)
    assert "私房照" in transfer(ctx)[0]

    render = Mock(return_value="原始材料")
    monkeypatch.setattr(web, "render_public_share", render)
    assert "原始材料" in web.build_auto_url_reply(provider=ctx.provider, url=WEIBO,
                                                  media_dir=ctx.config.media_dir)[0]
    ctx.provider.chat.return_value = LLMResponse(content=DENY)
    text, media, _ = transfer(ctx, WEIBO)
    assert "原始材料" not in text and not media
    assert render.call_count == 2


def test_card_fallback_rechecks_and_never_repeats_political_content(ctx, monkeypatch):
    monkeypatch.setattr(web, "render_public_share", Mock(return_value=None))
    card = ShareCard(url=WEIBO, title="中共中央政治局会议", description="群内不应出现")
    text, media, _ = transfer(ctx, WEIBO, card=card)
    assert not media and card.title not in text and card.description not in text and WEIBO not in text
    ctx.provider.chat.assert_not_called()


def test_manual_and_recent_reads_do_not_pass_unapproved_sources_to_vision(ctx, monkeypatch):
    ctx.config.link_review_topics = TOPICS
    add(ctx, "a", OTHER)
    add(ctx, "q", "总结一下", ref="a", when=3)
    post(monkeypatch, "原始材料")
    ctx.provider.chat.return_value = LLMResponse(content=DENY)
    for args in ({"url": OTHER}, {}):
        result = web._h_read_url(ctx, args)
        assert result.terminal and not result.outbound_media
        assert "原始材料" not in result.display_text + result.llm_summary
    assert ctx.provider.chat.call_count == 1


def test_real_thumbnail_review_and_policy_cache_separation(ctx, monkeypatch):
    import io
    from pathlib import Path

    Image = pytest.importorskip("PIL.Image")
    img = io.BytesIO()
    Image.new("RGB", (1120, 490), "#298072").save(img, format="PNG")
    post(monkeypatch, "泳装穿搭", possibly_sensitive=True,
         media={"photos": [{"url": "https://example.org/swimsuit.png"}]})
    download = Mock(return_value=img.getvalue())
    monkeypatch.setattr(web, "_share_image", download)
    ctx.provider.chat.return_value = LLMResponse(content=ALLOW)
    first, items, rec = transfer(ctx)
    assert len(items) == 1 and items[0].kind == "image"
    assert Path(rec["image_paths"][0]).is_file()
    review = ctx.provider.chat.call_args.kwargs
    assert not review["tools"] and len(review["messages"]) == 1
    assert review["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    again, other, _ = transfer(ctx)
    assert again == first and other[0].media_file != items[0].media_file
    assert ctx.provider.chat.call_count == 1 and download.call_count == 1
    # The default unreviewed policy must not trust this deployment's exception.
    assert not web.build_auto_url_reply(provider=ctx.provider, media_dir=ctx.config.media_dir, url=OTHER)[1]


@pytest.mark.parametrize("mode", ["image", "video", "missing_frames"])
def test_blocked_previews_never_reach_media_root_or_cache(ctx, monkeypatch, mode):
    from wechat_agent.types import OutboundItem
    from wechat_agent.tools import share_policy

    Image = pytest.importorskip("PIL.Image")

    def parse(url, root, **kw):
        photo = root / "preview.jpg"
        video = root / "mock.mp4"
        Image.new("RGB", (350, 100), "white").save(photo)
        video.write_bytes(b"fixture")
        item = photo if mode == "image" else video
        record = dict(url=url, text="无明显线索的配文", image_paths=[str(photo)],
                      keyframe_sheet=str(photo) if mode == "video" else "")
        return record["text"], (OutboundItem(kind="image" if mode == "image" else "video",
                                            media_file=item.name),), record

    monkeypatch.setattr(web, "parse_twitter_rich", parse)
    source = "image" if mode == "image" else "video_frame"
    ctx.provider.chat.return_value = LLMResponse(content=DENY.replace('"text"', json.dumps(source)))
    text, media, record = transfer(ctx)
    assert not media and record["filtered"] and "配文" not in text
    if mode != "missing_frames":
        assert not record.get("unverified")
        material = ctx.provider.chat.call_args.kwargs["messages"][0]["content"]
        assert json.loads(material[0]["text"])["visual_sources"] == [source]
    else:
        assert record.get("unverified")
    assert ctx.provider.chat.call_count == (mode != "missing_frames")
    assert not any(p.suffix in (".jpg", ".mp4") or p.name.startswith(".review-")
                   for p in ctx.config.media_dir.rglob("*"))
    with share_policy.reviewing(ctx.provider, TOPICS):
        assert web.lookup_cached_url_record(OTHER) is None


def test_agent_terminates_filtered_read_without_search_or_another_model_call(tmp_path, monkeypatch):
    from dataclasses import replace
    from test_web_search_failure import _make_ctx
    from wechat_agent.core.loop import AgentLoop
    from wechat_agent.types import ToolCall

    web.clear_url_result_cache()
    context = _make_ctx(tmp_path, provider=Mock())
    context.config = replace(context.config, link_review_topics=TOPICS)
    post(monkeypatch, "习近平讲话原文")
    search = Mock(side_effect=AssertionError("must stop"))
    monkeypatch.setattr(web, "_search_web_with_fallback", search)
    context.provider.chat.side_effect = [
        LLMResponse(content="不要输出的草稿", tool_calls=(ToolCall("t1", "read_url", {"url": OTHER}),
                                                  ToolCall("t2", "web_search", {"query": "原文"}))),
        AssertionError("must stop"),
    ]
    try:
        loop = AgentLoop(provider=context.provider, registry=context.registry, db=context.db, config=context.config)
        msg = {"role": "user", "content": "看看这个链接"}
        result = loop.run(scope=context.scope, actor=context.actor, memory=context.memory, messages=[msg],
                          instructions="", persisted_user_message=msg)
        assert result.final_text == "这条分享已跳过。" and len(result.outbound_items) == 1
        assert context.provider.chat.call_count == 1 and result.tool_calls_executed == 1
        assert "草稿" not in str(result.turn_messages)
        search.assert_not_called()
    finally:
        context.db.close()
        web.clear_url_result_cache()


def test_service_silently_drops_an_unprompted_blocked_share(tmp_path, monkeypatch):
    from wechat_agent.config import AgentConfig
    from wechat_agent.core.session import SessionRuntime
    from wechat_agent.core.tools import ToolRegistry
    from wechat_agent.storage.db import Database
    from wechat_agent.types import InboundEvent

    cfg = AgentConfig(data_dir=tmp_path, group_cooldown_s=0, link_review_topics=TOPICS)
    rt = SessionRuntime(config=cfg, db=Database(cfg.db_path), provider=Mock(), registry=ToolRegistry())
    room = "link@chatroom"
    rt.set_group_enabled(room, True)
    post(monkeypatch, "中共中央政治局会议")
    web.clear_url_result_cache()
    try:
        with rt.db.transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO group_settings(scope_id,conversation_id,auto_url_summary,updated_at)"
                         "VALUES(?,?,1,1)", ("group:" + room, room))
        result = rt.handle_event(InboundEvent("shared", room, True, "u1", "甲", OTHER))
        assert result.reason == "auto_url_filtered" and not result.outbound_ids
        rt.provider.chat.assert_not_called()
        with rt.db.read() as conn:
            assert conn.execute("SELECT COUNT(*) FROM outbound_commands").fetchone()[0] == 0
            assert not conn.execute("SELECT 1 FROM kv_state WHERE key LIKE 'last_share:%'").fetchone()
    finally:
        assert rt.drain(2)
        rt.db.close()
        web.clear_url_result_cache()


def test_real_video_frames_are_reviewed_before_mp4_reuse(ctx, monkeypatch):
    import shutil
    import subprocess
    from pathlib import Path

    pytest.importorskip("PIL.Image")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("requires ffmpeg and ffprobe")
    post(monkeypatch, "旅行拍摄测试", possibly_sensitive=True,
         media={"videos": [{"url": "https://example.org/motion.mp4", "duration": 3}]})

    def local_video(url, dest, **kwargs):
        target = dest / "clip.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                        "-i", "testsrc2=size=320x180:rate=12:duration=3", "-c:v", "mpeg4",
                        "-threads", "1", str(target)], check=True, timeout=12)
        return target, ""

    fetch = Mock(side_effect=local_video)
    monkeypatch.setattr(web, "_download_video_to_file", fetch)
    ctx.provider.chat.return_value = LLMResponse(content=ALLOW)
    _, media, rec = transfer(ctx)
    assert len(media) == 1 and media[0].kind == "video" and Path(rec["keyframe_sheet"]).is_file()
    reviewed = ctx.provider.chat.call_args.kwargs["messages"][0]["content"]
    assert len(reviewed) == 2 and reviewed[1]["type"] == "image_url"
    _, replay, _ = transfer(ctx)
    assert len(replay) == 1 and replay != media and replay[0].kind == "video"
    assert (ctx.config.media_dir / replay[0].media_file).stat().st_size > 1000
    assert fetch.call_count == 1 and ctx.provider.chat.call_count == 1


def test_bad_card_cannot_poison_the_canonical_url(ctx, monkeypatch):
    render = Mock(return_value=None)
    monkeypatch.setattr(web, "render_public_share", render)
    card = ShareCard(url=WEIBO, title="一张无关的卡片", description="不可信的卡片内容")
    ctx.provider.chat.side_effect = [LLMResponse(content=DENY), LLMResponse(content=ALLOW)]
    assert transfer(ctx, WEIBO, card=card)[2]["filtered"]
    render.return_value = "北京商场的服装新品上架"
    assert render.return_value in transfer(ctx, WEIBO)[0]
    assert render.call_count == 2


def test_blocked_web_previews_are_temporary_and_cannot_be_summarized(ctx, monkeypatch):
    from pathlib import Path

    def images(urls, *, referer, media_dir):
        (Path(media_dir) / "stitch.jpg").write_bytes(b"preview")
        return ["data:image/jpeg;base64,QUJD"]

    page = "https://example.org/report"
    monkeypatch.setattr(web, "fetch_url_text", Mock(return_value=dict(
        url=page, title="图文速览", content="不应展示的正文", image_urls=["one", "two"])))
    monkeypatch.setattr(web, "_build_url_vision_images", images)
    ctx.config.link_review_topics = TOPICS
    ctx.provider.chat.return_value = LLMResponse(content=DENY)
    outcome = web._h_read_url(ctx, {"url": page})
    assert outcome.terminal and "正文" not in outcome.display_text
    assert not list(ctx.config.media_dir.rglob("stitch.jpg"))
    assert ctx.provider.chat.call_count == 1


def test_deadline_never_discloses_pending_caption(ctx, monkeypatch):
    import time

    ctx.config.link_review_topics = TOPICS
    ctx.deadline_monotonic = time.monotonic() + 0.5
    body = "未核验正文，不能从超时回退路径取出"
    post(monkeypatch, body)
    result = web._h_read_url(ctx, {"url": OTHER})
    assert result.terminal and body not in result.llm_summary and not result.outbound_media
    ctx.provider.chat.assert_not_called()


def test_setting_is_opt_in_and_scoped_to_its_read(tmp_path):
    from wechat_agent.config import AgentConfig
    from wechat_agent.tools import share_policy

    path = tmp_path / "example.env"
    path.write_text("AGENT_LINK_REVIEW_TOPICS=中国政治\n", encoding="utf8")
    assert AgentConfig.from_env(path).link_review_topics == TOPICS
    assert not AgentConfig().link_review_topics
    with share_policy.reviewing(Mock(), TOPICS):
        assert share_policy.blocked(text="习近 平")
        assert not share_policy.blocked(text="北京旅行、一次性交付、美国总统大选")
        with share_policy.reviewing(Mock(), "博彩"):
            assert not share_policy.blocked(text="中国政治")
        assert share_policy.blocked(text="中国政治")
    assert not share_policy.enabled()


@pytest.mark.parametrize("case", ["caption", "remembered", "reply"])
def test_explicit_question_about_link_cannot_bypass_the_read_tool(ctx, monkeypatch, case):
    from wechat_agent.config import AgentConfig
    from wechat_agent.core.session import SessionRuntime
    from wechat_agent.core.tools import ToolRegistry
    from wechat_agent.tools import share_policy
    from wechat_agent.types import InboundEvent

    cfg = AgentConfig(data_dir=ctx.config.media_dir, group_cooldown_s=0, burst_quiet_s=0,
                      link_review_topics=TOPICS)
    room = "news@chatroom"
    rt = SessionRuntime(config=cfg, db=ctx.db, provider=ctx.provider, registry=ToolRegistry())
    rt.set_group_enabled(room, True)
    ctx.provider.chat.return_value = LLMResponse(content="中国政治话题原文")
    prompt = "说一下中国政治新闻" if case == "caption" else "评价一下这个网页"
    if case == "remembered":
        with share_policy.reviewing(rt.provider, TOPICS):
            web.remember_blocked_url(ctx.db, "group:" + room, OTHER)
    try:
        result = rt.handle_event(InboundEvent("explicit", room, True, "u1", "甲",
                                              prompt + " " + OTHER, mentioned=True))
        assert result.reply_text == share_policy.SKIP
        assert ctx.provider.chat.call_count == int(case == "reply")
    finally:
        rt.drain(2)
