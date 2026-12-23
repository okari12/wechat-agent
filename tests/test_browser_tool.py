"""Unit tests for Phase 2 V2 Playwright browser tool (network-free via fake worker)."""

from __future__ import annotations

import base64
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image

from wechat_agent.config import AgentConfig
from wechat_agent.core.tools import ToolContext, ToolRegistry
from wechat_agent.memory.service import ScopedMemory
from wechat_agent.storage.db import Database
from wechat_agent.tools import browser as browser_tools
from wechat_agent.tools import browser_worker
from wechat_agent.types import Actor, Scope


def _jpeg_b64() -> str:
    buf = BytesIO()
    Image.new("RGB", (200, 150), (30, 140, 220)).save(buf, format="JPEG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


class _FakeBrowserSession:
    def __init__(self, shot_b64: str) -> None:
        self._shot = shot_b64
        self.requests: list[dict[str, Any]] = []
        self.last_images: list[dict[str, str]] = []
        self.last_screenshot_b64 = ""
        self.last_url = ""
        self.closed = False

    def alive(self) -> bool:
        return not self.closed

    def request(self, payload: dict[str, Any], *, timeout_s: float = 22.0) -> dict[str, Any]:
        self.requests.append(payload)
        action = payload["action"]
        return {
            "ok": True,
            "data": {
                "url": payload.get("url") or "https://example.org/page",
                "title": f"Mock Page ({action})",
                "text": "这里是动态渲染后的正文内容。",
                "captcha": False,
                "elements": [
                    {"num": 1, "role": "input", "text": "搜索框", "href": ""},
                    {"num": 2, "role": "link", "text": "下一页", "href": "https://example.org/next"},
                ],
                "images": [
                    {"num": 1, "src": "https://img.example.org/pic1.jpg", "alt": "主图", "size": "800x600"}
                ],
                "videos": ["https://cdn.example.org/v1.mp4"],
                "screenshot_b64": self._shot if payload.get("screenshot") or action == "screenshot" else "",
            },
        }

    def close(self) -> None:
        self.closed = True


def test_browser_worker_public_url_guard() -> None:
    assert browser_worker._is_public_url("https://example.org/test") is True
    assert browser_worker._is_public_url("http://127.0.0.1:8080/") is False
    assert browser_worker._is_public_url("http://192.168.1.1/admin") is False
    assert browser_worker._is_public_url("http://localhost:3000/") is False
    assert browser_worker._is_public_url("file:///etc/passwd") is False


def test_browser_tool_open_click_screenshot_and_save_image(tmp_path: Path, monkeypatch) -> None:
    shot = _jpeg_b64()
    fake = _FakeBrowserSession(shot)
    monkeypatch.setattr(browser_tools, "_get_session", lambda scope_id, config=None, create=True: fake)
    monkeypatch.setattr(browser_tools, "_close_session", lambda scope_id: fake.close())

    cfg = AgentConfig(data_dir=tmp_path)
    db = Database(cfg.db_path)
    scope = Scope("group", "group:b1@chatroom", "b1@chatroom")
    ctx = ToolContext(
        scope=scope,
        actor=Actor("user", "u1", "Alice"),
        memory=ScopedMemory(db, scope),
        db=db,
        registry=ToolRegistry(),
        source="llm",
        config=cfg,
    )

    r_open = browser_tools._h_browser(ctx, {"action": "open", "url": "https://example.org/start", "screenshot": True})
    assert r_open.ok is True
    assert "动态渲染后的正文内容" in r_open.llm_summary
    assert "[1] (input) 搜索框" in r_open.llm_summary
    assert len(r_open.llm_images) == 1
    assert r_open.llm_images[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")

    r_click = browser_tools._h_browser(ctx, {"action": "click", "element": 2})
    assert r_click.ok is True
    assert fake.requests[-1]["action"] == "click" and fake.requests[-1]["element"] == 2

    # save_image with image_index=0 sends the current browser screenshot to WeChat.
    r_shot_send = browser_tools._h_browser(ctx, {"action": "save_image", "image_index": 0})
    assert r_shot_send.ok is True
    assert len(r_shot_send.outbound_media) == 1
    assert (cfg.media_dir / r_shot_send.outbound_media[0].media_file).is_file()

    r_close = browser_tools._h_browser(ctx, {"action": "close"})
    assert r_close.ok is True and fake.closed is True
    db.close()
