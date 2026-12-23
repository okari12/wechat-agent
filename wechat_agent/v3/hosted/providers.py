"""Explicit choices for the V3 service and opt-in model evaluation."""
from __future__ import annotations

import os
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx

from ..context import dialogue
from ..contracts import digest
from .capabilities import ProviderCapability
from .image_port import VerifiedImage
from .port import VerifiedSearch


@dataclass(frozen=True)
class NativeRead:
    """Operator attestation for this connection. No inference from the model's marketing name."""
    protocol: str
    model: str
    image_in: bool = False
    effort: bool = False
    endpoint: str = ""
    actions: bool = False
    chat_continuation: bool = False
    hosted: VerifiedSearch | None = field(default=None, repr=False)

    # Rotate after re-verifying a changed deployment even when its URL and model are unchanged.
    verification_id: str = field(default="", repr=False)

    hosted_image: VerifiedImage | None = field(default=None, repr=False)

    def __post_init__(self):
        if not isinstance(self.verification_id, str) or len(self.verification_id) > 128 or (
            self.verification_id and not self.verification_id.strip()
        ):
            raise ValueError("invalid_connection")
        if (self.protocol not in ("chat", "responses") or not self.model
                or any(type(flag) is not bool for flag in (self.image_in,self.effort,self.actions,self.chat_continuation))
                or (self.chat_continuation and self.protocol!="chat")):
            raise ValueError("invalid_connection")
        if self.hosted is not None and (not isinstance(self.hosted, VerifiedSearch)
                                        or not self.hosted.matches(self)):
            raise ValueError("invalid_hosted_connection")
        if self.hosted_image is not None and (
            not isinstance(self.hosted_image, VerifiedImage) or not self.hosted_image.matches(self)
        ):
            raise ValueError("invalid_image_connection")

    @property
    def exchange(self):
        inputs = ("text", "tool_result") + (("image",) if self.image_in else ())
        return ProviderCapability("exchange", self.protocol, 1, inputs, "Turn._invoke", None)

    @property
    def capabilities(self):
        return (self.exchange, *(p.capability for p in (self.hosted, self.hosted_image) if p))

    @property
    def key(self):
        key = digest(self.primary_key, self.hosted.identity) if self.hosted else self.primary_key
        return digest(key, self.hosted_image.identity) if self.hosted_image else key

    @property
    def primary_key(self):
        return digest(
            "read-v3", vars(self.exchange), self.model, self.endpoint, self.effort,
            self.actions, self.chat_continuation, self.verification_id,
        )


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
        effort = "" if getattr(args,"native_read",False) and not getattr(args,"native_effort",False) else "low"
        provider = CodexResponsesProvider(auth_path=args.codex_auth, model=args.model, require_completion=True,
                                          reasoning_effort=effort)
        provider.message_formatter = dialogue.render_messages
        return provider
    from wechat_agent.providers.openai_compat import OpenAICompatProvider
    _check_endpoint(args.base_url)
    provider = OpenAICompatProvider(base_url=args.base_url, api_key=os.environ.get("WECHAT_V3_MODEL_KEY", ""),
                                    model=args.model, require_completion=True,
                                    chat_continuation=getattr(args, "chat_continuation", False))
    provider.message_formatter = dialogue.render_messages
    if urlsplit(args.base_url).hostname == "api.deepseek.com":
        provider.output_limit_parameter = "max_tokens"
        provider.effort_map = {"medium": "high"}
    return provider


def _check_endpoint(endpoint):
    url = urlsplit(endpoint)
    if (not url.hostname or url.username is not None or url.password is not None or url.query or url.fragment
            or url.port == 0 or "\\" in endpoint or any(c.isspace() for c in endpoint)
            or not (url.scheme == "https" or (url.scheme == "http" and url.hostname in ("127.0.0.1", "::1")))):
        raise ValueError("invalid_provider_url")


@contextmanager
def fast_for(args):
    """Optional independent text-only connection. Never reuse the primary credential or its rates."""
    endpoint, model = args.fast_base_url, args.fast_model
    rates_path = getattr(args, "fast_model_pricing", None)
    verified = getattr(args, "fast_verified_output_limit", False)
    if not (model or endpoint or rates_path or verified):
        yield None
        return
    if not endpoint or not model or not re.fullmatch(r"[\w./:-]{1,128}", model, re.ASCII):
        raise ValueError("invalid_fast_config")
    _check_endpoint(endpoint)
    from wechat_agent.providers.openai_compat import OpenAICompatProvider

    from ..policy import metering
    key = os.environ.get("WECHAT_V3_FAST_KEY", "")
    if not key and urlsplit(endpoint).hostname not in ("127.0.0.1", "::1"):
        yield None
        return
    try:
        rates = metering.load(rates_path, model) if rates_path else None
    except (ArithmeticError, RecursionError):
        raise ValueError("invalid_fast_rates") from None
    provider = OpenAICompatProvider(base_url=endpoint, api_key=key, model=model, require_completion=True)
    try:
        provider.message_formatter = dialogue.render_messages
        if urlsplit(endpoint).hostname == "api.deepseek.com":
            provider.output_limit_parameter = "max_tokens"
            provider.fast_effort = "none"
        provider.verified_output_limit = verified
        provider.fast_rates = rates
        yield provider
    finally:
        provider.close()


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
