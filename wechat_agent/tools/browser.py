"""Unrestricted public Playwright browser tool for V2.

Gives the agent a stateful Chromium browser per conversation scope (`open`, `click`,
`type`, `scroll`, `back`, `screenshot`, `save_image`, `close`), feeding live screenshots
into the model's native vision and allowing discovered images/screenshots to be sent to
WeChat via V2's outbound media pipeline.
"""

from __future__ import annotations

import base64
import json
import os
import select
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from wechat_agent.core.tools import ToolContext, ToolRegistry, ToolSpec
from wechat_agent.tools.images import _download_valid_image, _is_public_image_url
from wechat_agent.types import OutboundItem, ToolResult

_IDLE_TTL_S = 180.0
_MAX_SESSIONS = 2
_WORKER_SCRIPT = Path(__file__).resolve().with_name("browser_worker.py")


def _find_browser_python(config: Any = None) -> str:
    explicit = (
        (getattr(config, "browser_python", None) if config is not None else None)
        or os.getenv("AGENT_BROWSER_PYTHON", "")
    ).strip()
    if explicit and Path(explicit).is_file():
        return explicit
    repo_venv = Path(__file__).resolve().parents[2] / ".venv-browser" / "bin" / "python"
    if repo_venv.is_file():
        return str(repo_venv)
    return sys.executable


def _find_browser_executable(config: Any = None) -> str:
    explicit = (
        (getattr(config, "browser_executable", None) if config is not None else None)
        or os.getenv("AGENT_BROWSER_EXECUTABLE", "")
        or os.getenv("WECHAT_V3_CHROMIUM", "")
    ).strip()
    if explicit and Path(explicit).is_file():
        return explicit
    v3_chrome = Path("/opt/wechat-v3/chromium-bin/chrome-linux64/chrome")
    if v3_chrome.is_file():
        return str(v3_chrome)
    return ""


@dataclass
class _BrowserSession:
    scope_id: str
    proc: subprocess.Popen[str]
    lock: threading.Lock = field(default_factory=threading.Lock)
    last_used: float = field(default_factory=time.monotonic)
    last_images: list[dict[str, str]] = field(default_factory=list)
    last_screenshot_b64: str = ""
    last_url: str = ""

    def alive(self) -> bool:
        return self.proc.poll() is None

    def request(self, payload: dict[str, Any], *, timeout_s: float = 22.0) -> dict[str, Any]:
        with self.lock:
            self.last_used = time.monotonic()
            if not self.alive() or self.proc.stdin is None or self.proc.stdout is None:
                raise RuntimeError("browser_worker_dead")
            self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
            ready, _, _ = select.select([self.proc.stdout], [], [], timeout_s)
            if not ready:
                self.close()
                raise TimeoutError("browser_worker_timeout")
            line = self.proc.stdout.readline()
            if not line:
                self.close()
                raise RuntimeError("browser_worker_eof")
            return json.loads(line)

    def close(self) -> None:
        try:
            if self.proc.poll() is None:
                try:
                    if self.proc.stdin:
                        self.proc.stdin.write('{"action":"close"}\n')
                        self.proc.stdin.flush()
                    self.proc.wait(timeout=2.0)
                except Exception:
                    self.proc.kill()
                    self.proc.wait(timeout=2.0)
        except Exception:
            pass


_MANAGER_LOCK = threading.Lock()
_SESSIONS: dict[str, _BrowserSession] = {}


def _spawn_session(scope_id: str, config: Any = None) -> _BrowserSession:
    py = _find_browser_python(config)
    exe = _find_browser_executable(config)
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    if exe:
        env["WECHAT_BROWSER_EXECUTABLE"] = exe
    proc = subprocess.Popen(
        [py, "-u", str(_WORKER_SCRIPT)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        env=env,
    )
    ready, _, _ = select.select([proc.stdout], [], [], 18.0)
    if not ready or proc.stdout is None:
        proc.kill()
        raise RuntimeError("browser_launch_timeout")
    line = proc.stdout.readline()
    if not line:
        proc.kill()
        raise RuntimeError("browser_launch_failed")
    hello = json.loads(line)
    if not hello.get("ok"):
        proc.kill()
        raise RuntimeError(str(hello.get("error") or "browser_launch_error"))
    return _BrowserSession(scope_id=scope_id, proc=proc)


def _prune_sessions_locked(now: float) -> None:
    stale = [sid for sid, s in _SESSIONS.items() if not s.alive() or now - s.last_used > _IDLE_TTL_S]
    for sid in stale:
        _SESSIONS.pop(sid).close()
    while len(_SESSIONS) >= _MAX_SESSIONS:
        oldest_sid = min(_SESSIONS, key=lambda sid: _SESSIONS[sid].last_used)
        _SESSIONS.pop(oldest_sid).close()


def _get_session(scope_id: str, *, config: Any = None, create: bool = True) -> _BrowserSession | None:
    now = time.monotonic()
    with _MANAGER_LOCK:
        existing = _SESSIONS.get(scope_id)
        if existing is not None:
            if existing.alive() and now - existing.last_used <= _IDLE_TTL_S:
                existing.last_used = now
                return existing
            _SESSIONS.pop(scope_id, None)
            existing.close()
        if not create:
            return None
        _prune_sessions_locked(now)
        session = _spawn_session(scope_id, config)
        _SESSIONS[scope_id] = session
        return session


def _close_session(scope_id: str) -> None:
    with _MANAGER_LOCK:
        session = _SESSIONS.pop(scope_id, None)
    if session is not None:
        session.close()


def _format_snapshot(data: dict[str, Any]) -> str:
    lines = [
        f"页面：{data.get('title') or '（无标题）'}",
        f"URL：{data.get('url') or ''}",
    ]
    if data.get("captcha"):
        lines.append("⚠️ 该页面出现人机验证/安全验证，请直接告知用户无法自动通过验证。")
    text = str(data.get("text") or "").strip()
    if text:
        lines.append("\n【页面正文】\n" + text[:3200])
    elements = data.get("elements") or ()
    if elements:
        lines.append("\n【可操作元素（用于 click / type）】")
        for el in elements[:24]:
            href = f" -> {el['href']}" if el.get("href") else ""
            lines.append(f"[{el['num']}] ({el['role']}) {el['text']}{href}")
    images = data.get("images") or ()
    if images:
        lines.append("\n【页面可见图片（可用 save_image + image_index 发送到群里）】")
        for im in images[:10]:
            alt = f" {im['alt']}" if im.get("alt") else ""
            lines.append(f"[图{im['num']}] ({im.get('size', '')}){alt} {im['src']}")
    videos = data.get("videos") or ()
    if videos:
        lines.append("\n【页面视频直链】\n" + "\n".join(videos[:4]))
    return "\n".join(lines)


def _h_browser(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    action = str(args.get("action") or "open").strip().lower()
    scope_id = ctx.scope.scope_id

    if action == "close":
        _close_session(scope_id)
        return ToolResult(ok=True, data={"closed": True}, display_text="已关闭浏览器会话。", llm_summary="已关闭浏览器会话。")

    if action == "save_image":
        media_dir = ctx.config.media_dir if ctx.config is not None else None
        if media_dir is None:
            return ToolResult(ok=False, error="media_dir_unavailable", display_text="媒体目录未就绪。", llm_summary="媒体目录未就绪。")
        media_dir.mkdir(parents=True, exist_ok=True)
        session = _get_session(scope_id, config=ctx.config, create=False)
        image_index = args.get("image_index")
        url = str(args.get("url") or "").strip()

        # image_index == 0 sends the current browser screenshot directly to WeChat.
        if image_index == 0 or str(image_index) == "0":
            if session is None:
                return ToolResult(ok=False, error="no_browser_session", display_text="当前没有打开的浏览器页面。", llm_summary="请先调用 browser(action='open') 打开页面。")
            b64 = session.last_screenshot_b64
            if not b64:
                resp = session.request({"action": "screenshot"}, timeout_s=12.0)
                if resp.get("ok"):
                    b64 = str((resp.get("data") or {}).get("screenshot_b64") or "")
                    session.last_screenshot_b64 = b64
            if not b64:
                return ToolResult(ok=False, error="screenshot_unavailable", display_text="截图失败。", llm_summary="未能截取当前页面图片。")
            filename = f"browser_shot_{uuid.uuid4().hex[:8]}.jpg"
            (media_dir / filename).write_bytes(base64.b64decode(b64))
            item = OutboundItem(kind="image", media_url=f"/wechat/agent/media/{filename}", media_file=filename)
            return ToolResult(
                ok=True,
                data={"file": filename, "source": "screenshot"},
                display_text="已截取网页画面准备发送。",
                llm_summary="已保存当前网页截图，将在本轮回复中发出。",
                outbound_media=(item,),
            )

        if not url and image_index is not None and session is not None:
            try:
                idx = int(image_index)
            except (TypeError, ValueError):
                idx = -1
            if 1 <= idx <= len(session.last_images):
                url = str(session.last_images[idx - 1].get("src") or "")
        if not url or not _is_public_image_url(url):
            return ToolResult(
                ok=False,
                error="image_not_found",
                display_text="未找到对应的公网图片链接。",
                llm_summary="未找到对应的公网图片，请传入有效的 image_index（0=页面截图，1..N=页面图片）或公网 url。",
            )
        downloaded = _download_valid_image({"img_src": url, "url": session.last_url if session else ""}, timeout_s=10.0)
        if downloaded is None:
            return ToolResult(ok=False, error="image_download_failed", display_text="下载网页图片失败。", llm_summary="该网页图片下载失败或尺寸过小，可换一张或用 image_index=0 发网页截图。")
        raw, ext, w, h, _ = downloaded
        filename = f"browser_img_{uuid.uuid4().hex[:8]}.{ext}"
        (media_dir / filename).write_bytes(raw)
        item = OutboundItem(kind="image", media_url=f"/wechat/agent/media/{filename}", media_file=filename)
        return ToolResult(
            ok=True,
            data={"file": filename, "size": f"{w}x{h}"},
            display_text="已保存网页图片准备发送。",
            llm_summary=f"已保存网页原图（{w}x{h}），将在本轮回复中发出。",
            outbound_media=(item,),
        )

    if action == "open":
        url = str(args.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            return ToolResult(ok=False, error="invalid_url", display_text="请提供 http/https 公网链接。", llm_summary="open 操作需要有效的 http/https 链接。")

    need_create = action == "open"
    try:
        session = _get_session(scope_id, config=ctx.config, create=need_create)
    except Exception as exc:
        msg = f"浏览器启动失败（{type(exc).__name__}）。"
        return ToolResult(ok=False, error=str(exc), display_text=msg, llm_summary=msg)
    if session is None:
        msg = "当前没有打开的网页，请先调用 browser(action='open', url='...')。"
        return ToolResult(ok=False, error="no_browser_session", display_text=msg, llm_summary=msg)

    deadline = float(getattr(ctx, "deadline_monotonic", 0.0) or 0.0)
    timeout_s = 20.0 if deadline <= 0 else max(4.0, min(20.0, deadline - time.monotonic() - 4.0))
    req_payload = {
        "action": action,
        "url": str(args.get("url") or "").strip(),
        "element": args.get("element") or 0,
        "text": str(args.get("text") or ""),
        "submit": bool(args.get("submit", False)),
        "direction": str(args.get("direction") or "down"),
        "amount": int(args.get("amount") or 700),
        "screenshot": bool(args.get("screenshot", action == "screenshot")),
        "full_page": bool(args.get("full_page", False)),
        "timeout_ms": int(timeout_s * 1000),
    }
    try:
        resp = session.request(req_payload, timeout_s=timeout_s + 3.0)
    except Exception as exc:
        _close_session(scope_id)
        msg = f"浏览器操作超时或中断（{type(exc).__name__}）。"
        return ToolResult(ok=False, error=str(exc), display_text=msg, llm_summary=msg)

    if not resp.get("ok"):
        err = str(resp.get("error") or "browser_failed")
        return ToolResult(ok=False, error=err, display_text=f"浏览器操作失败：{err}", llm_summary=f"浏览器操作失败：{err}")

    data = dict(resp.get("data") or {})
    b64 = str(data.pop("screenshot_b64", "") or "")
    session.last_images = list(data.get("images") or ())
    session.last_url = str(data.get("url") or "")
    if b64:
        session.last_screenshot_b64 = b64

    summary = _format_snapshot(data)
    llm_images: tuple[dict[str, Any], ...] = ()
    image_note = ""
    if b64:
        llm_images = ({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},)
        image_note = f"这是当前浏览器页面「{data.get('title') or data.get('url')}」的实时截图，请直接观察页面内容。"

    return ToolResult(
        ok=True,
        data={
            "url": data.get("url", ""),
            "title": data.get("title", ""),
            "captcha": bool(data.get("captcha", False)),
            "elements_count": len(data.get("elements") or ()),
            "images_count": len(data.get("images") or ()),
            "videos": list(data.get("videos") or ()),
        },
        display_text=summary[:1200],
        llm_summary=summary,
        llm_images=llm_images,
        llm_image_note=image_note,
    )


def register_browser_tools(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="browser",
            expose_to_llm=True,
            expensive=True,
            description=(
                "真实 Chromium 浏览器工具，可打开任意公网网页、点击链接/按钮、在输入框输入搜索、滚动翻页、"
                "截图查看画面，或把网页里的图片/截图发送到微信。"
                "当普通 read_url 读不到动态渲染页面、需要点进结果页/交互查看、或需要截取网页画面时调用。"
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["open", "click", "type", "scroll", "back", "screenshot", "save_image", "close"],
                        "description": "浏览器动作：open打开网页、click点编号元素、type输入文本、scroll滚动、back返回、screenshot截图观察、save_image发送网页图片或截图、close关闭",
                    },
                    "url": {"type": "string", "description": "open 要打开的公网 http/https URL，或 save_image 指定的图片 URL"},
                    "element": {"type": "integer", "minimum": 1, "maximum": 30, "description": "click/type 目标元素编号（来自上次返回的 [1]~[30]）"},
                    "text": {"type": "string", "description": "type 要输入的文字"},
                    "submit": {"type": "boolean", "description": "type 输入后是否按回车提交"},
                    "direction": {"type": "string", "enum": ["down", "up"], "description": "scroll 方向"},
                    "amount": {"type": "integer", "minimum": 200, "maximum": 3000, "description": "scroll 滚动像素"},
                    "screenshot": {"type": "boolean", "description": "是否在本次动作后同时附带页面截图供视觉观察"},
                    "full_page": {"type": "boolean", "description": "screenshot 时是否整页截图"},
                    "image_index": {"type": "integer", "minimum": 0, "maximum": 12, "description": "save_image 用：0=发送当前网页截图，1..12=发送页面可见图片编号"},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
            handler=_h_browser,
        )
    )
