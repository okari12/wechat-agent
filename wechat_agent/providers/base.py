"""Minimal stateless LLMProvider interface."""

from __future__ import annotations

import time
from functools import wraps

import httpx

from wechat_agent.observability import span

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
        reasoning_effort: str | None = None,
        max_output_tokens: int | None = None,
    ) -> LLMResponse: ...


CONNECTION_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout)


def retry_connection(chat):
    """Retry only connection establishment, never replay a partially read response."""
    @wraps(chat)
    def wrapped(self, *, timeout_s=40.0, **kwargs):
        deadline = time.monotonic() + timeout_s
        remaining = timeout_s
        for attempt, delay in enumerate((0.3, 0.9, None), 1):
            try:
                with span("request", count=attempt):
                    return chat(self, timeout_s=remaining, **kwargs)
            except CONNECTION_ERRORS:
                if delay is None or deadline - time.monotonic() <= delay:
                    raise
                with span("retry", status="retry", count=attempt):
                    time.sleep(delay)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
    return wrapped


def response_usage(usage, input_key, output_key):
    """Retain explicit zeroes. Missing or malformed accounting must not look like a free call."""
    counters = usage if isinstance(usage, dict) else {}
    details = counters.get(input_key + "_details") or {}
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    if cached is None:
        cached = counters.get("prompt_cache_hit_tokens", 0)
    values = counters.get(input_key), counters.get(output_key), cached

    def valid(n):
        return type(n) is int and 0 <= n <= 100_000_000

    inputs, outputs, cached = (v if valid(v) else 0 for v in values)
    return dict(input_tokens=inputs, output_tokens=outputs,
                cached_input_tokens=cached if cached <= inputs else 0,
                usage_reported=all(valid(v) for v in values) and cached <= inputs)
