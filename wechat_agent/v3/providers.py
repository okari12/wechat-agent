"""Explicit choices for the V3 service and opt-in model evaluation."""
from __future__ import annotations

import os
from urllib.parse import urlsplit


def provider_for(args):
    if args.codex_auth:
        from wechat_agent.providers.codex_responses import CodexResponsesProvider
        return CodexResponsesProvider(auth_path=args.codex_auth, model=args.model)
    from wechat_agent.providers.openai_compat import OpenAICompatProvider
    url = urlsplit(args.base_url)
    if (not url.hostname or url.username or url.password or url.query or url.fragment
            or not (url.scheme == "https" or (url.scheme == "http" and url.hostname in ("127.0.0.1", "::1")))):
        raise ValueError("invalid_provider_url")
    return OpenAICompatProvider(base_url=args.base_url, api_key=os.environ.get("WECHAT_V3_MODEL_KEY", ""),
                                model=args.model)
