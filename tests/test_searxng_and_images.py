"""Tests for Phase 1 V2 upgrades: SearXNG web search + visual search_images/send_images."""

from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path
from typing import Any, Sequence

import httpx
from PIL import Image

from wechat_agent.config import AgentConfig
from wechat_agent.core.loop import AgentLoop
from wechat_agent.core.tools import ToolContext, ToolRegistry
from wechat_agent.memory.service import ScopedMemory
from wechat_agent.storage.db import Database
from wechat_agent.tools import images as img_tools
from wechat_agent.tools import web
from wechat_agent.tools.all import register_all_tools
from wechat_agent.types import Actor, LLMResponse, Scope, ToolCall


def _png_bytes(color: tuple[int, int, int], size: tuple[int, int] = (240, 240)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def test_searxng_preferred_in_web_search_with_fallback(monkeypatch) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.host == "127.0.0.1":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"title": "SearXNG Result", "url": "https://example.org/a", "content": "来自本地 SearXNG"}
                    ]
                },
            )
        return httpx.Response(500)

    monkeypatch.setattr(
        web, "_make_http_client", lambda **kw: httpx.Client(transport=httpx.MockTransport(handler))
    )
    res = web._search_web_with_fallback(
        "测试问题", searxng_url="http://127.0.0.1:18790", tavily_key=""
    )
    assert res["ok"] is True
    assert res["provider"] == "searxng"
    assert res["snippets"][0]["title"] == "SearXNG Result"
    assert any("127.0.0.1:18790/search" in u for u in calls)


def test_searxng_failure_falls_back_to_duckduckgo(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "127.0.0.1":
            return httpx.Response(503)
        return httpx.Response(
            200,
            text='<a class="result__a" href="https://example.org/b">DDG Title</a>'
            '<a class="result__snippet">DDG Snippet</a>',
        )

    monkeypatch.setattr(
        web, "_make_http_client", lambda **kw: httpx.Client(transport=httpx.MockTransport(handler))
    )
    res = web._search_web_with_fallback(
        "测试问题", searxng_url="http://127.0.0.1:18790", tavily_key=""
    )
    assert res["ok"] is True
    assert res["provider"] == "duckduckgo"
    assert res["providers_tried"] == ["searxng", "duckduckgo"]


def test_visual_search_images_and_send_images_end_to_end_in_agent_loop(
    tmp_path: Path, monkeypatch
) -> None:
    red = _png_bytes((220, 40, 40))
    blue = _png_bytes((40, 80, 220))
    tiny = _png_bytes((0, 0, 0), size=(32, 32))

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "127.0.0.1:18790/search" in url:
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"title": "Private", "img_src": "http://127.0.0.1/secret.png", "url": "https://example.org"},
                        {"title": "Tiny", "img_src": "https://img.example.org/tiny.png", "url": "https://example.org"},
                        {"title": "Red Cat", "img_src": "https://img.example.org/red.png", "url": "https://example.org/1"},
                        {"title": "Blue Cat", "img_src": "https://img.example.org/blue.png", "url": "https://example.org/2"},
                    ]
                },
            )
        if url.endswith("/tiny.png"):
            return httpx.Response(200, content=tiny)
        if url.endswith("/red.png"):
            return httpx.Response(200, content=red)
        if url.endswith("/blue.png"):
            return httpx.Response(200, content=blue)
        return httpx.Response(404)

    monkeypatch.setattr(
        img_tools, "_make_http_client", lambda **kw: httpx.Client(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(
        img_tools, "_is_public_image_url", lambda u: not u.startswith("http://127.0.0.1")
    )

    class _VisionScriptedProvider:
        def __init__(self) -> None:
            self.calls: list[list[dict[str, Any]]] = []
            self._step = 0

        def chat(self, *, instructions: str, messages: Sequence[dict[str, Any]], tools=(), **kw) -> LLMResponse:
            self.calls.append(list(messages))
            self._step += 1
            if self._step == 1:
                return LLMResponse(
                    tool_calls=(ToolCall("c1", "search_images", {"query": "可爱猫猫", "count": 4}),)
                )
            if self._step == 2:
                return LLMResponse(
                    tool_calls=(ToolCall("c2", "send_images", {"ids": ["2"]}),)
                )
            return LLMResponse(content="挑了张蓝猫给你，挺好看的。")

    cfg = AgentConfig(data_dir=tmp_path, searxng_url="http://127.0.0.1:18790")
    db = Database(cfg.db_path)
    reg = ToolRegistry()
    register_all_tools(reg, config=cfg)
    scope = Scope("group", "group:g1@chatroom", "g1@chatroom", display_name="测试群")
    actor = Actor("user", "u1", "Alice")
    prov = _VisionScriptedProvider()
    loop = AgentLoop(provider=prov, registry=reg, db=db, config=cfg, max_model_turns=5, max_tool_calls=6)

    user_msg = {"role": "user", "content": "给我找张可爱猫猫照片"}
    res = loop.run(
        scope=scope,
        actor=actor,
        memory=ScopedMemory(db, scope),
        instructions="你是刻晴。",
        messages=[user_msg],
        persisted_user_message=user_msg,
    )

    assert res.final_text == "挑了张蓝猫给你，挺好看的。"
    assert len(res.outbound_items) == 2
    assert res.outbound_items[0].kind == "text"
    assert res.outbound_items[1].kind == "image"
    saved_file = cfg.media_dir / res.outbound_items[1].media_file
    assert saved_file.is_file() and saved_file.read_bytes() == blue

    # Vision contact sheet was fed into turn 2 working_messages, but NEVER persisted into turn_messages!
    turn2_last = prov.calls[1][-1]
    assert turn2_last["role"] == "user"
    assert isinstance(turn2_last["content"], list)
    assert any(p.get("type") == "image_url" for p in turn2_last["content"])
    assert "data:image/jpeg;base64," not in json.dumps(res.turn_messages, ensure_ascii=False)
    db.close()
