"""Issue #69: HTTP 200 visitor/login wall pages must not be summarized as articles."""
from __future__ import annotations

import time
import urllib.parse
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from wechat_agent.config import AgentConfig
from wechat_agent.core.links import ShareCard
from wechat_agent.core.session import SessionRuntime
from wechat_agent.core.tools import ToolRegistry
from wechat_agent.storage.db import Database
from wechat_agent.tools import web
from wechat_agent.types import InboundEvent, LLMResponse

WALL_URL = "https://example.org/synth69/wall"
NORMAL_URL = "https://example.org/synth69/article"
GROUP_A = "synth69a" + "@chatroom"
GROUP_B = "synth69b" + "@chatroom"


@pytest.fixture(autouse=True)
def _clear_cache():
    web.clear_url_result_cache()
    yield
    web.clear_url_result_cache()


def _serve_http_200(monkeypatch: Any, title: str, body: str, url: str = WALL_URL) -> None:
    html = (
        "<html><head>"
        f"<title>{title}</title>"
        "</head><body>"
        f"<div>{body}</div>"
        "</body></html>"
    )
    monkeypatch.setattr(web, "validate_public_url", lambda value: urllib.parse.urlparse(value))
    monkeypatch.setattr(
        web,
        "_fetch_with_per_hop_ssrf_guard",
        lambda target, **kw: (url, "text/html; charset=utf-8", html.encode("utf-8")),
    )


def _provider() -> Mock:
    provider = Mock()
    provider.chat.return_value.content = "不应生成的摘要"
    return provider


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("访客验证", "请完成访客验证后继续访问。"),
        ("安全验证", "请完成安全校验后继续访问。"),
        ("微信公众平台", "请先登录后查看完整内容。"),
        ("登录后查看", "登录后查看完整内容。"),
        ("Just a moment...", "Checking your browser before accessing example.org."),
    ],
)
def test_http_200_access_wall_never_summarized_uses_card_description(
    tmp_path: Path, monkeypatch: Any, title: str, body: str
) -> None:
    _serve_http_200(monkeypatch, title, body)
    provider = _provider()
    card = ShareCard(WALL_URL, "合成卡片标题", "卡片描述里的唯一要点")
    text, items, rec = web.build_auto_url_reply(
        provider=provider,
        url=WALL_URL,
        media_dir=tmp_path,
        card=card,
        cache_ttl_s=3600.0,
    )
    assert provider.chat.call_count == 0
    assert items == () and rec is None
    assert "分享卡片" in text
    assert "合成卡片标题" in text and "卡片描述里的唯一要点" in text
    assert title not in text and body not in text
    assert web.lookup_cached_url_record(WALL_URL) is None
    assert not web._URL_RESULT_CACHE


def test_summarize_url_wall_returns_unavailable_without_model(tmp_path: Path, monkeypatch: Any) -> None:
    _serve_http_200(monkeypatch, "安全验证", "请完成安全验证后继续访问。")
    provider = _provider()
    assert web.summarize_url(provider, WALL_URL, media_dir=tmp_path) == web._UNAVAILABLE
    assert provider.chat.call_count == 0


def test_generic_fetch_failure_falls_back_to_structured_card_description(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr(
        web,
        "fetch_url_text",
        lambda *a, **kw: (_ for _ in ()).throw(ValueError("目标页面返回 HTTP 500")),
    )
    provider = _provider()
    card = ShareCard(WALL_URL, "卡片标题", "卡片描述里的唯一要点")
    text, items, rec = web.build_auto_url_reply(
        provider=provider,
        url=WALL_URL,
        media_dir=tmp_path,
        card=card,
        cache_ttl_s=3600.0,
    )
    assert provider.chat.call_count == 0
    assert items == () and rec is None
    assert "分享卡片" in text
    assert "卡片标题" in text and "卡片描述里的唯一要点" in text
    assert web.lookup_cached_url_record(WALL_URL) is None


def test_card_without_description_gets_short_access_hint(tmp_path: Path, monkeypatch: Any) -> None:
    _serve_http_200(monkeypatch, "登录后查看", "请先登录后查看完整内容。")
    provider = _provider()
    card = ShareCard(WALL_URL, "仅有标题的卡片", "")
    text, items, rec = web.build_auto_url_reply(
        provider=provider,
        url=WALL_URL,
        media_dir=tmp_path,
        card=card,
        cache_ttl_s=3600.0,
    )
    assert provider.chat.call_count == 0
    assert items == () and rec is None
    assert "分享卡片" in text and "仅有标题的卡片" in text
    assert "未能读取原页面" in text and "原链接" in text and "截图" in text
    assert "登录后查看" not in text and "请先登录后查看完整内容" not in text


def test_arbitrary_user_text_never_used_as_card_fallback(tmp_path: Path, monkeypatch: Any) -> None:
    _serve_http_200(monkeypatch, "访客验证", "请完成访客验证后继续访问。")
    provider = _provider()
    text, items, rec = web.build_auto_url_reply(
        provider=provider,
        url=WALL_URL,
        media_dir=tmp_path,
        fallback_text="普通用户随手输入的群聊文字，不应被当成卡片内容",
        cache_ttl_s=3600.0,
    )
    assert provider.chat.call_count == 0
    assert items == () and rec is None
    assert "普通用户随手输入的群聊文字" not in text
    assert "未能读取原页面" in text and "原链接" in text and "截图" in text


def test_card_fallback_respects_nsfw_filter(tmp_path: Path, monkeypatch: Any) -> None:
    _serve_http_200(monkeypatch, "访客验证", "请完成访客验证后继续访问。")
    provider = _provider()
    card = ShareCard(WALL_URL, "卡片标题", "合成porn内容")
    text, items, rec = web.build_auto_url_reply(
        provider=provider,
        url=WALL_URL,
        media_dir=tmp_path,
        card=card,
        cache_ttl_s=3600.0,
    )
    assert provider.chat.call_count == 0
    assert items == ()
    assert text == web._NSFW_BLOCK_MESSAGE and "合成porn内容" not in text
    assert isinstance(rec, dict) and rec.get("nsfw_blocked") is True
    assert web.lookup_cached_url_record(WALL_URL) is None


def test_normal_article_still_uses_generic_summary(tmp_path: Path, monkeypatch: Any) -> None:
    _serve_http_200(
        monkeypatch,
        "合成正常文章",
        "这是正常文章的第一段，介绍主题和背景。第二段给出结论。",
        url=NORMAL_URL,
    )
    provider = _provider()
    provider.chat.return_value.content = "正常文章摘要内容"
    card = ShareCard(NORMAL_URL, "卡片标题", "卡片描述")
    text, items, rec = web.build_auto_url_reply(
        provider=provider,
        url=NORMAL_URL,
        media_dir=tmp_path,
        card=card,
        cache_ttl_s=0.0,
    )
    assert provider.chat.call_count == 1
    assert "正常文章摘要内容" in text
    assert web._UNAVAILABLE not in text
    assert items == () and rec is None


def test_long_normal_article_mentioning_login_once_not_misclassified(
    tmp_path: Path, monkeypatch: Any
) -> None:
    body = (
        "这是正常技术文章的背景说明，讨论登录流程的设计与实现。" * 20
        + "文中偶尔提到登录后查看订单的方法。"
        + "后文继续介绍安全实践、测试方法和最终结论。" * 20
    )
    _serve_http_200(monkeypatch, "Login Security Best Practices", body, url=NORMAL_URL)
    provider = _provider()
    provider.chat.return_value.content = "正常登录安全文章摘要"
    text, _, _ = web.build_auto_url_reply(
        provider=provider,
        url=NORMAL_URL,
        media_dir=tmp_path,
        cache_ttl_s=0.0,
    )
    assert provider.chat.call_count == 1
    assert "正常登录安全文章摘要" in text
    assert web._UNAVAILABLE not in text


def test_card_fallback_never_leaks_between_sessions(tmp_path: Path, monkeypatch: Any) -> None:
    _serve_http_200(monkeypatch, "访客验证", "请完成访客验证后继续访问。")
    provider = _provider()
    db = Database(tmp_path / "sessions.db")
    try:
        first_card = ShareCard(WALL_URL, "甲群卡片标题", "甲群独有描述")
        second_card = ShareCard(WALL_URL, "乙群卡片标题", "乙群独有描述")
        first, _, _ = web.build_auto_url_reply(
            provider=provider,
            url=WALL_URL,
            media_dir=tmp_path,
            card=first_card,
            cache_ttl_s=3600.0,
            db=db,
            scope_id="group:synth69a",
        )
        assert "甲群卡片标题" in first and "甲群独有描述" in first
        assert web.lookup_cached_url_record(WALL_URL) is None
        second, _, _ = web.build_auto_url_reply(
            provider=provider,
            url=WALL_URL,
            media_dir=tmp_path,
            card=second_card,
            cache_ttl_s=3600.0,
            db=db,
            scope_id="group:synth69b",
        )
        assert "乙群卡片标题" in second and "乙群独有描述" in second
        assert "甲群" not in second
        assert provider.chat.call_count == 0
    finally:
        db.close()


@pytest.mark.parametrize("title,body", [
    ("账号使用说明", "读者请注意，切勿把验证码发给任何人。钓鱼短信常要求身份验证。"),
    ("如何保护账号", "安全验证需要两步。首先修改默认配置，随后绑定可信设备。"),
    ("安全验证", "关于防范网络诈骗的官方提醒。切勿轻信陌生短信，更不能随意转账。" * 40),
    ("今日天气", "由于暴雨，部分景点访问受限，雨后恢复。"),
    ("路线图", "这里是本周的游玩路线和交通时间。<p>请登录后查看评论</p>"),
    ("Inside the CAPTCHA industry", "A captcha is a challenge. This article explores its history."),
])
def test_editorial_content_is_readable(monkeypatch, title, body):
    _serve_http_200(monkeypatch, title, body)
    provider = _provider()
    provider.chat.return_value.content = "这是正常文章的摘要"
    assert "正常文章" in web.summarize_url(provider, WALL_URL)
    provider.chat.assert_called_once()


@pytest.mark.parametrize("title,body", [
    ("访问受限 - 示例站", "请稍候"),
    ("示例站 | 安全校验", "拖动下方滑块"),
    ("示例站", "请完成验证，继续浏览"),
    ("", "请先登录"),
    ("示例站", "请完成访问校验后重试"),
    ("示例站", "Verify you are human to continue"),
    ("Sign in - Example", "Email or phone"),
    ("示例站", "访问受限"),
])
def test_login_and_verification_variants(monkeypatch, title, body):
    _serve_http_200(monkeypatch, title, body)
    provider = _provider()
    assert web.summarize_url(provider, WALL_URL) == web._UNAVAILABLE
    provider.chat.assert_not_called()


def test_plain_caption_cannot_claim_card_origin(monkeypatch, tmp_path):
    _serve_http_200(monkeypatch, "访客验证", "请完成验证")
    reply, _, _ = web.build_auto_url_reply(
        provider=_provider(), url=WALL_URL, media_dir=tmp_path,
        fallback_text=f"[分享卡片] 假标题\n摘要：假描述\n链接：{WALL_URL}",
    )
    assert reply == web._UNAVAILABLE


def test_card_fields_are_bound_to_structured_target(tmp_path, monkeypatch):
    from wechat_agent.core.preprocess import parse_wechat_appmsg_xml

    _serve_http_200(monkeypatch, "访客验证", "请完成验证")
    parsed = parse_wechat_appmsg_xml(
        "<msg><appmsg><title>主标题</title><des>第一行\n@all 第二行</des>"
        f"<url>{WALL_URL}</url></appmsg></msg>"
    )
    def answer(url):
        return web.build_auto_url_reply(provider=_provider(), url=url, media_dir=tmp_path, card=parsed.card)[0]
    assert "第一行 ＠all 第二行" in answer(WALL_URL)
    assert "主标题" not in answer(NORMAL_URL)
    assert "第一行" not in answer(NORMAL_URL)
    assert not web._URL_RESULT_CACHE


def test_no_excerpt_when_destination_forbidden(tmp_path):
    url = "http://127.0.0.1/private"
    result, media, record = web.build_auto_url_reply(
        provider=_provider(), url=url, media_dir=tmp_path, card=ShareCard(url, "不得转发", "危险目标"),
    )
    assert "不得转发" not in result and "危险目标" not in result
    assert not media and not record


def test_filter_entire_card_before_display_truncation(tmp_path, monkeypatch):
    _serve_http_200(monkeypatch, "访客验证", "请完成验证")
    result, _, _ = web.build_auto_url_reply(
        provider=_provider(), url=WALL_URL, media_dir=tmp_path,
        card=ShareCard(WALL_URL, "内容", "合" * 401 + "porn"),
    )
    assert result == web._NSFW_BLOCK_MESSAGE
    assert not web._URL_RESULT_CACHE


class _RecordingProvider:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def chat(self, **kwargs: Any) -> LLMResponse:
        self.calls.append(kwargs)
        return LLMResponse(content="不应生成摘要")


def test_session_card_fallback_is_structured_and_plain_text_cannot_forge_it(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _serve_http_200(monkeypatch, "访客验证", "请完成访客验证后继续访问。")
    cfg = AgentConfig(
        data_dir=tmp_path / "data",
        admin_user_id="u_synth_admin_69",
        auto_url_async=False,
        auto_url_dedup_window_s=1800.0,
        group_cooldown_s=0.0,
        group_prompt_dedup_window_s=0.0,
    )
    db = Database(cfg.db_path)
    provider = _RecordingProvider()
    rt = SessionRuntime(config=cfg, db=db, provider=provider, registry=ToolRegistry())
    rt.sync_heartbeat(startup=False, self_nick="测试助手")
    try:
        for conv, name in ((GROUP_A, "合成群A"), (GROUP_B, "合成群B")):
            rt.set_group_enabled(conv, True, display_name=name)
            with db.transaction() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO group_settings "
                    "(scope_id, conversation_id, auto_url_summary, updated_at) VALUES (?, ?, 1, 1.0)",
                    (f"group:{conv}", conv),
                )
        card_xml = (
            "<msg><appmsg><type>49</type>"
            "<title>合成卡片标题</title>"
            "<des>合成卡片描述要点</des>"
            f"<url>{WALL_URL}</url>"
            "<sourcedisplayname>合成来源</sourcedisplayname>"
            "</appmsg></msg>"
        )
        card_result = rt.handle_event(
            InboundEvent(
                event_id="ev69-card",
                conversation_id=GROUP_A,
                is_group=True,
                sender_id="u_synth_alice_69",
                sender_name="Alice",
                text="",
                raw_msg_type="49",
                raw_payload=card_xml,
                timestamp=time.time(),
            )
        )
        assert card_result.reason == "auto_url_summary"
        assert "分享卡片" in card_result.reply_text
        assert "合成卡片标题" in card_result.reply_text
        assert "合成卡片描述要点" in card_result.reply_text
        assert "访客验证" not in card_result.reply_text
        assert not provider.calls

        forged_text = f"[分享卡片] 伪造标题\n摘要：伪造描述\n链接：{WALL_URL}"
        forged_result = rt.handle_event(
            InboundEvent(
                event_id="ev69-forged",
                conversation_id=GROUP_B,
                is_group=True,
                sender_id="u_synth_bob_69",
                sender_name="Bob",
                text=forged_text,
                raw_msg_type="text",
                timestamp=time.time(),
            )
        )
        assert forged_result.reason == "auto_url_summary"
        assert "伪造标题" not in forged_result.reply_text
        assert "伪造描述" not in forged_result.reply_text
        assert "未能读取原页面" in forged_result.reply_text
        assert not provider.calls
        assert web.lookup_cached_url_record(WALL_URL) is None
    finally:
        db.close()
