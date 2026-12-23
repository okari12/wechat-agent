"""Standard OpenAI-compatible Chat Completions HTTP provider.

Works out-of-the-box with DeepSeek, Qwen, OpenAI, Gemini OpenAI-compat, and local gateways.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import httpx

from wechat_agent.providers.base import response_usage, retry_connection
from wechat_agent.providers.tls import client_verify
from wechat_agent.types import LLMResponse

from .response_events import chat_calls


class OpenAICompatProvider:
    billing = None
    protocol = "chat"
    output_limit_parameter = "max_completion_tokens"
    effort_map: dict[str, str] = {}
    message_formatter = None

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        require_completion: bool = False,
        chat_continuation: bool = False,
    ) -> None:
        self._require_completion = require_completion
        self.chat_continuation = chat_continuation
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._model = model
        self.meter_model = model
        self._client = httpx.Client(verify=client_verify())

    @retry_connection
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
    ) -> LLMResponse:
        rendered = self.message_formatter(messages) if self.message_formatter else messages
        full_messages: list[dict[str, Any]] = [
            {"role": "system", "content": instructions},
            *rendered,
        ]
        body: dict[str, Any] = {
            "model": self._model,
            "messages": full_messages,
        }
        if max_output_tokens is not None:
            body[self.output_limit_parameter] = max_output_tokens
        if reasoning_effort:
            body["reasoning_effort"] = self.effort_map.get(reasoning_effort, reasoning_effort)
        if any("_response_items" in m for m in messages):
            raise ValueError("wrong_protocol")
        if any("reasoning_content" in m and not (self.chat_continuation and m["role"]=="assistant"
               and m.get("tool_calls")) for m in messages):
            raise ValueError("unexpected_continuation")
        if tools:
            if any(t.get("type") != "function" for t in tools):
                raise ValueError("unsupported_tool")
            body["tools"] = list(tools)
            body["tool_choice"] = "auto"

        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        def send():
            resp = self._client.post(
                f"{self._base_url}/chat/completions", headers=headers, json=body, timeout=timeout_s,
            )
            if resp.status_code >= 400:
                error = RuntimeError(f"OpenAI-compat HTTP {resp.status_code}: {resp.text[:300]}")
                error.rejected = resp.status_code < 500
                raise error
            return resp.json()

        data = self.billing.chat(body, session_key, send) if self.billing else send()
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        content = str(msg.get("content") or "").strip()

        usage = data.get("usage") or {}
        continued = None
        try:
            if msg.get("refusal") or (msg.get("content") is not None and not isinstance(msg["content"], str)):
                raise ValueError("undeliverable_message")
            parsed_calls = chat_calls(msg.get("tool_calls") or ())
            reason = choice.get("finish_reason")
            if not reason and not self._require_completion:
                reason = "tool_calls" if parsed_calls else "stop"
            if reason != ("tool_calls" if parsed_calls else "stop"):
                raise ValueError("invalid_finish")
            if self.chat_continuation and parsed_calls and msg.get("reasoning_content") is not None:
                continued = msg["reasoning_content"]
                if not isinstance(continued,str) or len(continued)>200000:
                    raise ValueError("invalid_continuation")
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
            reason, parsed_calls, content,continued = "incomplete", (), "",None
        return LLMResponse(
            content=content,
            tool_calls=tuple(parsed_calls),
            finish_reason=reason,
            **response_usage(usage, "prompt_tokens", "completion_tokens"),
            raw_model=str(data.get("model") or self._model),
            chat_continuation=continued,
        )

    def close(self) -> None:
        self._client.close()
