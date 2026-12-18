"""Explicit choices for the V3 service and opt-in model evaluation."""
from __future__ import annotations

from contextlib import contextmanager
import os
from types import SimpleNamespace
import re
from urllib.parse import urlsplit

import httpx


def failure_code(exc):
    """Return a fixed code only. Upstream messages may include secrets or request text."""
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "model_timeout"
    if isinstance(exc, httpx.ConnectError):
        return "model_connection"
    if isinstance(exc, httpx.TransportError):
        return "model_transport"
    if type(exc).__name__ == "CodexAuthError":
        return "model_auth"
    match = re.match(r"^(?:OpenAI-compat )?HTTP ([45][0-9]{2})\b", str(exc))
    if match:
        status = int(match[1])
        if status in (401, 403):
            return "model_auth"
        if status == 429:
            return "model_rate_limit"
        return "model_server" if status >= 500 else "model_rejected"
    return "model_unavailable"


def provider_for(args):
    if args.codex_auth:
        from wechat_agent.providers.codex_responses import CodexResponsesProvider
        return CodexResponsesProvider(auth_path=args.codex_auth, model=args.model, require_completion=True)
    from wechat_agent.providers.openai_compat import OpenAICompatProvider
    url = urlsplit(args.base_url)
    if (not url.hostname or url.username or url.password or url.query or url.fragment
            or not (url.scheme == "https" or (url.scheme == "http" and url.hostname in ("127.0.0.1", "::1")))):
        raise ValueError("invalid_provider_url")
    return OpenAICompatProvider(base_url=args.base_url, api_key=os.environ.get("WECHAT_V3_MODEL_KEY", ""),
                                model=args.model, require_completion=True)


@contextmanager
def speech_for(input_enabled, output_enabled, *, transport=None):
    """Expose only the explicitly enabled directions. The adapter never sees a cloud key."""
    if not input_enabled and not output_enabled:
        yield None
        return
    from wechat_agent.providers.dashscope_voice import DashScopeVoice, VoiceError
    with httpx.Client(timeout=httpx.Timeout(35, connect=5), trust_env=False, transport=transport) as client:
        try:
            service = DashScopeVoice(client, os.environ.get("DASHSCOPE_API_KEY", ""),
                                     workspace=os.environ.get("DASHSCOPE_WORKSPACE_ID", ""))
        except VoiceError:
            raise ValueError("invalid_speech_config") from None
        yield SimpleNamespace(transcribe=service.transcribe if input_enabled else None,
                              synthesize=service.synthesize if output_enabled else None)
