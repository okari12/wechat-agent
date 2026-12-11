"""Minimal stateless LLMProvider interface."""

from __future__ import annotations

from typing import Any, Protocol, Sequence

from wechat_agent.types import LLMResponse


class LLMProvider(Protocol):
    """Unified stateless interface for both Codex Responses API and OpenAI-compatible APIs."""

    def chat(
        self,
        *,
        instructions: str,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]] = (),
        timeout_s: float = 40.0,
        session_key: str = "",
    ) -> LLMResponse: ...
