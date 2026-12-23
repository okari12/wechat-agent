"""Direct HTTP provider for ChatGPT Plus Codex Responses API.

Reads `~/.codex/auth.json` (with locked atomic token refresh on 401/expiry) and speaks
the OpenAI Responses SSE protocol (`store: false`), eliminating `codex-cli` subprocess
startup overhead while preserving native Function Calling and multimodal image input.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import threading
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from wechat_agent.providers.base import retry_connection
from wechat_agent.types import LLMResponse

from .response_events import HOSTED, Events, chat_calls, function

DEFAULT_CODEX_URL = "https://chatgpt.com/backend-api/codex/responses"
OAUTH_TOKEN_URL = "https://auth.openai.com/oauth/token"
CODEX_OAUTH_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"


class CodexAuthError(RuntimeError):
    """Raised when Codex OAuth credentials are missing or cannot be refreshed."""


class CodexProviderError(RuntimeError):
    """Raised on upstream Codex Responses API errors."""


def _jwt_exp(token: str) -> float:
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return 0.0
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")).decode("utf-8"))
        return float(data.get("exp") or 0.0)
    except (ValueError, TypeError, AttributeError, OverflowError, RecursionError):
        return 0.0


def _convert_messages_to_responses_input(messages: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert internal Chat-Completions-style messages to Responses API `input` items."""
    items: list[dict[str, Any]] = []
    for msg in messages:
        if "reasoning_content" in msg:
            raise ValueError("wrong_protocol")
        role = str(msg.get("role") or "user")
        content = msg.get("content")

        if role == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": str(msg.get("tool_call_id") or ""),
                    "output": str(content or ""),
                }
            )
            continue

        if role == "assistant":
            replayed = []
            for continuation in msg.get("_response_items", ()):
                if continuation.get("type") == "function_call":
                    replayed.append(function(continuation["call_id"], continuation["name"], continuation["arguments"]))
                elif continuation.get("type") != "reasoning" or not continuation.get("encrypted_content"):
                    raise ValueError("invalid_continuation")
                items.append(continuation)
            if replayed:
                if tuple(replayed) != chat_calls(msg.get("tool_calls")):
                    raise ValueError("continuation_mismatch")
                continue
            text_val = str(content or "").strip() if isinstance(content, str) else ""
            if text_val:
                items.append(
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": text_val}],
                    }
                )
            for tc in msg.get("tool_calls") or ():
                fn = tc.get("function") or {}
                args = fn.get("arguments")
                if not isinstance(args, str):
                    args = json.dumps(args or {}, ensure_ascii=False)
                items.append(
                    {
                        "type": "function_call",
                        "call_id": str(tc.get("id") or ""),
                        "name": str(fn.get("name") or ""),
                        "arguments": args,
                    }
                )
            continue

        # "system" (ephemeral cards / ambient) -> "developer" role, "user" -> "user"
        resp_role = "developer" if role == "system" else "user"
        if isinstance(content, list):
            parts: list[dict[str, Any]] = []
            for part in content:
                ptype = part.get("type")
                if ptype == "text":
                    parts.append({"type": "input_text", "text": str(part.get("text") or "")})
                elif ptype == "image_url":
                    url = str((part.get("image_url") or {}).get("url") or "")
                    if url:
                        parts.append({"type": "input_image", "image_url": url})
            if parts:
                items.append({"type": "message", "role": resp_role, "content": parts})
        else:
            text_val = str(content or "")
            items.append(
                {
                    "type": "message",
                    "role": resp_role,
                    "content": [{"type": "input_text", "text": text_val}],
                }
            )
    return items


def _convert_tools_to_responses_tools(tools: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for t in tools:
        if t.get("type") in HOSTED.values():
            converted.append(dict(t))
            continue
        if t.get("type") not in (None, "function"):
            raise ValueError("unsupported_tool")
        fn = t.get("function") if t.get("type") == "function" else t
        if not isinstance(fn, dict):
            continue
        converted.append(
            {
                "type": "function",
                "name": str(fn.get("name") or ""),
                "description": str(fn.get("description") or ""),
                "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
                **({"strict": fn["strict"]} if type(fn.get("strict")) is bool else {}),
            }
        )
    return converted


class CodexResponsesProvider:
    """Direct stateless HTTP SSE client for ChatGPT Plus Codex Responses API."""
    protocol = "responses"

    def __init__(
        self,
        *,
        auth_path: Path,
        model: str = "gpt-5.3-codex",
        reasoning_effort: str = "low",
        url: str = DEFAULT_CODEX_URL,
        originator: str = "wechat-agent",
        require_completion: bool = False,
    ) -> None:
        self._require_completion = require_completion
        self._auth_path = auth_path.expanduser()
        self._model = model
        self.meter_model = model
        self._reasoning_effort = reasoning_effort
        self._url = url
        self._originator = originator
        self._auth_lock = threading.Lock()
        self._client = httpx.Client(http2=False)

    def _read_auth(self) -> tuple[str, str, str]:
        if not self._auth_path.is_file():
            raise CodexAuthError(f"Codex auth file not found: {self._auth_path}")
        data = json.loads(self._auth_path.read_text(encoding="utf-8"))
        tokens = data.get("tokens") or {}
        access = str(tokens.get("access_token") or "").strip()
        refresh = str(tokens.get("refresh_token") or "").strip()
        account_id = str(tokens.get("account_id") or "").strip()
        if not access or not account_id:
            raise CodexAuthError("Missing access_token or account_id in Codex auth.json")
        return access, refresh, account_id

    def _refresh_token_locked(self, refresh_token: str) -> tuple[str, str]:
        if not refresh_token:
            raise CodexAuthError("No refresh_token available to renew Codex OAuth token")
        resp = self._client.post(
            OAUTH_TOKEN_URL,
            json={
                "grant_type": "refresh_token",
                "client_id": CODEX_OAUTH_CLIENT_ID,
                "refresh_token": refresh_token,
            },
            timeout=20.0,
        )
        if resp.status_code >= 400:
            raise CodexAuthError(f"OAuth token refresh failed ({resp.status_code}): {resp.text[:240]}")
        payload = resp.json()
        new_access = str(payload.get("access_token") or "").strip()
        new_refresh = str(payload.get("refresh_token") or refresh_token).strip()
        if not new_access:
            raise CodexAuthError("OAuth refresh response missing access_token")

        data = json.loads(self._auth_path.read_text(encoding="utf-8"))
        tokens = data.setdefault("tokens", {})
        tokens["access_token"] = new_access
        tokens["refresh_token"] = new_refresh
        if payload.get("id_token"):
            tokens["id_token"] = payload["id_token"]
        data["last_refresh"] = datetime.now(timezone.utc).isoformat()
        account_id = str(tokens.get("account_id") or "").strip()

        # Atomic replace so concurrent readers never observe a half-written file
        fd, tmp_name = tempfile.mkstemp(dir=str(self._auth_path.parent), prefix=".auth.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2)
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, self._auth_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return new_access, account_id

    def _get_credentials(self, *, force_refresh: bool = False) -> tuple[str, str]:
        with self._auth_lock:
            access, refresh, account_id = self._read_auth()
            exp = _jwt_exp(access)
            if force_refresh or (exp > 0 and exp - time.time() < 120):
                return self._refresh_token_locked(refresh)
            return access, account_id

    def _build_headers(self, access: str, account_id: str, session_key: str) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {access}",
            "chatgpt-account-id": account_id,
            "OpenAI-Beta": "responses=experimental",
            "originator": self._originator,
            "User-Agent": "wechat-agent (python)",
            "accept": "text/event-stream",
            "content-type": "application/json",
        }
        if session_key:
            headers["session-id"] = hashlib.sha256(session_key.encode("utf-8")).hexdigest()
        return headers

    def _send_sse(
        self,
        headers: dict[str, str],
        body: dict[str, Any],
        timeout_s: float,
    ) -> LLMResponse:
        events = Events()
        end = time.monotonic() + timeout_s
        size = 0
        with self._client.stream("POST", self._url, headers=headers, json=body, timeout=timeout_s) as resp:
            if resp.status_code == 401:
                raise CodexAuthError("HTTP 401 Unauthorized from Codex Responses API")
            if resp.status_code >= 400:
                err_body = resp.read().decode("utf-8", errors="replace")[:400]
                raise CodexProviderError(f"HTTP {resp.status_code}: {err_body}")

            for raw_line in resp.iter_lines():
                size += len(raw_line)
                if time.monotonic() >= end:
                    raise httpx.ReadTimeout("stream_deadline")
                if size > 32 << 20:
                    raise CodexProviderError("response_too_large")
                if not raw_line.startswith("data:"):
                    continue
                data = raw_line[5:].strip()
                if data and data != "[DONE]":
                    events.feed(data)
        return events.result(self._model, require_completion=self._require_completion)

    billing = None
    supports_serial_calls = True
    message_formatter = None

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
        parallel_tool_calls: bool = True,
    ) -> LLMResponse:
        rendered = self.message_formatter(messages) if self.message_formatter else messages
        body: dict[str, Any] = {
            "model": self._model,
            "instructions": instructions,
            "input": _convert_messages_to_responses_input(rendered),
            "store": False,
            "stream": True,
            "tool_choice": "auto",
            "parallel_tool_calls": parallel_tool_calls,
        }
        if max_output_tokens is not None:
            body["max_output_tokens"] = max_output_tokens
        effort = self._reasoning_effort if reasoning_effort is None else reasoning_effort
        if effort:
            body["reasoning"] = {"effort": effort}
        if session_key:
            body["prompt_cache_key"] = hashlib.sha256(session_key.encode("utf-8")).hexdigest()
        converted_tools = _convert_tools_to_responses_tools(tools)
        if converted_tools:
            body["tools"] = converted_tools
            if self._require_completion:
                body["include"] = ["reasoning.encrypted_content"]
                if any(t["type"] == "web_search" for t in converted_tools):
                    body["include"].append("web_search_call.action.sources")

        def send():
            access, account_id = self._get_credentials(force_refresh=False)
            try:
                return self._send_sse(self._build_headers(access, account_id, session_key), body, timeout_s)
            except CodexAuthError:
                access, account_id = self._get_credentials(force_refresh=True)
                return self._send_sse(self._build_headers(access, account_id, session_key), body, timeout_s)

        if not self.billing:
            return send()
        return self.billing.unpriced(self._model, session_key, send)

    def close(self) -> None:
        self._client.close()
