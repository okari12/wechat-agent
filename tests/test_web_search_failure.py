"""Failure-path tests for the `web_search` tool (synthetic, network-free)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Sequence

import httpx
import pytest

from wechat_agent.config import AgentConfig
from wechat_agent.core.loop import AgentLoop
from wechat_agent.core.tools import ToolContext, ToolRegistry
from wechat_agent.memory.service import ScopedMemory
from wechat_agent.providers.base import LLMProvider
from wechat_agent.storage.db import Database
from wechat_agent.tools import web
from wechat_agent.tools.all import register_all_tools
from wechat_agent.types import Actor, LLMResponse, Scope, ToolCall

REPO_ROOT = Path(__file__).resolve().parent.parent
SYNTHETIC_KEY = "sk-" + "synthetic-issue15-key"
DDG_HTML = (
    '<div><a class="result__a" href="https://example.test/ddg">合成备用结果</a>'
    '<a class="result__snippet">合成摘要内容</a></div>'
)
TAVILY_JSON = {
    "results": [
        {
            "title": "合成主源结果",
            "url": "https://example.test/tavily",
            "content": "合成主源摘要",
        }
    ]
}


class _StaticProvider:
    def __init__(self, *, content: str = "合成整理答案", exc: Exception | None = None) -> None:
        self.content = content
        self.exc = exc
        self.calls: list[dict[str, Any]] = []

    def chat(
        self,
        *,
        instructions: str,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]] = (),
        timeout_s: float = 40.0,
        session_key: str = "",
    ) -> LLMResponse:
        self.calls.append({"instructions": instructions, "messages": list(messages)})
        if self.exc is not None:
            raise self.exc
        return LLMResponse(content=self.content)


class _ScriptedProvider:
    def __init__(self, responses: Sequence[LLMResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def chat(
        self,
        *,
        instructions: str,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]] = (),
        timeout_s: float = 40.0,
        session_key: str = "",
    ) -> LLMResponse:
        self.calls.append({"instructions": instructions, "messages": list(messages), "tools": list(tools)})
        if self._responses:
            return self._responses.pop(0)
        return LLMResponse(content="默认合成回复")


def _make_ctx(tmp_path: Path, *, provider: LLMProvider | None = None) -> ToolContext:
    db = Database(tmp_path / "agent.db")
    cfg = AgentConfig(
        data_dir=tmp_path / "data",
        personas_dir=REPO_ROOT / "personas",
        skills_dir=REPO_ROOT / "skills",
    )
    scope = Scope("group", "group:g_synth@chatroom", "g_synth@chatroom", display_name="合成测试群")
    actor = Actor("user", "u_alice", "Alice", is_admin=False)
    reg = ToolRegistry()
    register_all_tools(reg, config=cfg)
    return ToolContext(
        scope=scope,
        actor=actor,
        memory=ScopedMemory(db, scope),
        db=db,
        registry=reg,
        source="llm",
        config=cfg,
        provider=provider or _StaticProvider(),
    )


def _install_transport(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]
) -> None:
    def _client(**kwargs: Any) -> httpx.Client:
        allowed = {k: v for k, v in kwargs.items() if k in {"timeout", "follow_redirects"}}
        return httpx.Client(transport=httpx.MockTransport(handler), **allowed)

    monkeypatch.setattr(web, "_make_http_client", _client)
    monkeypatch.setattr(web.time, "sleep", lambda _seconds: None)


def test_tavily_exception_falls_back_to_duckduckgo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAVILY_API_KEY", SYNTHETIC_KEY)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        calls.append(host)
        if host == "api.tavily.com":
            raise httpx.ReadTimeout("synthetic timeout", request=request)
        if host == "html.duckduckgo.com":
            return httpx.Response(200, text=DDG_HTML)
        raise AssertionError(f"unexpected host {host}")

    _install_transport(monkeypatch, handler)
    provider = _StaticProvider(content="基于备用源的合成答案")
    ctx = _make_ctx(tmp_path, provider=provider)
    res = web._h_web_search(ctx, {"query": "合成测试问题"})

    assert res.ok is True
    assert res.data["provider"] == "duckduckgo"
    assert res.data["degraded"] is True
    assert res.data["providers_tried"] == ["tavily", "duckduckgo"]
    assert calls.count("html.duckduckgo.com") == 1
    assert len(calls) <= 4
    assert "基于备用源的合成答案" in res.llm_summary
    assert "已检索" not in res.llm_summary
    assert "已查证" not in res.llm_summary


@pytest.mark.parametrize(
    "tavily_mode",
    ["empty_results", "http_500", "bad_json", "no_results_field"],
)
def test_tavily_unusable_200_or_http_error_falls_back_to_duckduckgo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tavily_mode: str
) -> None:
    monkeypatch.setenv("TAVILY_API_KEY", SYNTHETIC_KEY)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        calls.append(host)
        if host == "api.tavily.com":
            if tavily_mode == "http_500":
                return httpx.Response(500, json={"detail": "synthetic upstream error"})
            if tavily_mode == "bad_json":
                return httpx.Response(200, text="not-json")
            if tavily_mode == "empty_results":
                return httpx.Response(200, json={"results": []})
            return httpx.Response(200, json={"answer": "no results key"})
        if host == "html.duckduckgo.com":
            return httpx.Response(200, text=DDG_HTML)
        raise AssertionError(f"unexpected host {host}")

    _install_transport(monkeypatch, handler)
    ctx = _make_ctx(tmp_path)
    res = web._h_web_search(ctx, {"query": "合成测试问题"})

    assert res.ok is True
    assert res.data["provider"] == "duckduckgo"
    assert res.data["degraded"] is True
    assert calls.count("html.duckduckgo.com") == 1
    assert len(calls) <= 4


def test_both_sources_fail_returns_structured_degraded_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAVILY_API_KEY", SYNTHETIC_KEY)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        calls.append(host)
        if host == "api.tavily.com":
            return httpx.Response(503, json={"detail": SYNTHETIC_KEY})
        if host == "html.duckduckgo.com":
            return httpx.Response(429, text="rate limited")
        raise AssertionError(f"unexpected host {host}")

    _install_transport(monkeypatch, handler)
    provider = _StaticProvider()
    ctx = _make_ctx(tmp_path, provider=provider)
    res = web._h_web_search(ctx, {"query": "合成测试问题"})

    assert res.ok is False
    assert res.error
    assert res.data["degraded"] is True
    assert res.data["providers_tried"] == ["tavily", "duckduckgo"]
    assert isinstance(res.data["attempts"], int)
    assert 2 <= res.data["attempts"] <= 4
    assert calls.count("api.tavily.com") <= 2
    assert calls.count("html.duckduckgo.com") <= 2
    assert len(calls) <= 4
    assert provider.calls == []
    combined = res.display_text + "\n" + res.llm_summary + "\n" + json.dumps(res.data, ensure_ascii=False)
    assert "联网检索暂不可用" in res.display_text
    assert "联网检索暂不可用" in res.llm_summary
    assert "已检索" not in combined
    assert "已查证" not in combined
    assert SYNTHETIC_KEY not in combined
    assert "合成测试问题" in res.display_text


def test_duckduckgo_challenge_page_is_failure_without_tavily_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "html.duckduckgo.com":
            return httpx.Response(
                200,
                text="<html><body>Unfortunately, bots use DuckDuckGo too. anomaly challenge</body></html>",
            )
        raise AssertionError(f"unexpected host {request.url.host}")

    _install_transport(monkeypatch, handler)
    ctx = _make_ctx(tmp_path)
    res = web._h_web_search(ctx, {"query": "合成测试问题"})

    assert res.ok is False
    assert res.data["degraded"] is True
    assert res.data["providers_tried"] == ["duckduckgo"]
    assert 1 <= res.data["attempts"] <= 2
    assert len(calls) <= 2
    assert "联网检索暂不可用" in res.llm_summary
    assert "已检索" not in res.llm_summary


def test_provider_chat_failure_is_captured_as_degraded_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAVILY_API_KEY", SYNTHETIC_KEY)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "api.tavily.com":
            return httpx.Response(200, json=TAVILY_JSON)
        raise AssertionError(f"unexpected host {request.url.host}")

    _install_transport(monkeypatch, handler)
    provider = _StaticProvider(exc=RuntimeError("synthetic provider secret detail"))
    ctx = _make_ctx(tmp_path, provider=provider)
    res = web._h_web_search(ctx, {"query": "合成测试问题"})

    assert res.ok is False
    assert res.data["degraded"] is True
    assert res.data["providers_tried"] == ["tavily"]
    assert res.data["attempts"] == 1
    assert res.data["provider"] == "tavily"
    assert "联网检索暂不可用" in res.llm_summary
    assert "synthetic provider secret detail" not in res.llm_summary
    assert "已检索" not in res.llm_summary
    assert len(calls) == 1


def test_agent_loop_feeds_degraded_tool_result_back_to_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAVILY_API_KEY", SYNTHETIC_KEY)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.tavily.com":
            return httpx.Response(502, text="bad gateway")
        if request.url.host == "html.duckduckgo.com":
            raise httpx.ConnectError("synthetic connect failure", request=request)
        raise AssertionError(f"unexpected host {request.url.host}")

    _install_transport(monkeypatch, handler)
    db = Database(tmp_path / "loop.db")
    cfg = AgentConfig(
        data_dir=tmp_path / "data",
        personas_dir=REPO_ROOT / "personas",
        skills_dir=REPO_ROOT / "skills",
    )
    reg = ToolRegistry()
    register_all_tools(reg, config=cfg)
    provider = _ScriptedProvider(
        [
            LLMResponse(
                content="",
                tool_calls=(
                    ToolCall(
                        call_id="call_ws_1",
                        name="web_search",
                        arguments={"query": "合成测试问题"},
                    ),
                ),
                finish_reason="tool_calls",
            ),
            LLMResponse(content="当前联网检索不可用，我不会把群聊猜测当作事实。"),
        ]
    )
    loop = AgentLoop(provider=provider, registry=reg, db=db, config=cfg)
    scope = Scope("group", "group:g_synth@chatroom", "g_synth@chatroom", display_name="合成测试群")
    actor = Actor("user", "u_alice", "Alice", is_admin=False)
    res = loop.run(
        scope=scope,
        actor=actor,
        memory=ScopedMemory(db, scope),
        instructions="你是合成测试助手",
        messages=[{"role": "user", "content": "合成测试问题"}],
        persisted_user_message={"role": "user", "content": "合成测试问题"},
    )

    assert res.final_text == "当前联网检索不可用，我不会把群聊猜测当作事实。"
    assert len(provider.calls) == 2
    tool_msgs = [m for m in provider.calls[1]["messages"] if m.get("role") == "tool"]
    assert len(tool_msgs) == 1
    assert tool_msgs[0]["tool_call_id"] == "call_ws_1"
    payload = json.loads(tool_msgs[0]["content"])
    assert payload["ok"] is False
    assert "联网检索暂不可用" in payload["summary"]
    assert payload["error"]
    assert payload["data"]["degraded"] is True
    assert payload["data"]["providers_tried"] == ["tavily", "duckduckgo"]
    assert res.tool_traces[0].ok is False
    assert res.tool_traces[0].tool_name == "web_search"
    db.close()


def test_core_policy_requires_disclosing_search_failure_and_no_rumor_as_fact() -> None:
    from wechat_agent.memory.context import CORE_POLICY

    assert "联网检索" in CORE_POLICY
    assert "群聊传闻" in CORE_POLICY
    assert "已证实" in CORE_POLICY
    assert "web_search" not in CORE_POLICY
