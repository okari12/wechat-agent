"""Opt-in single-scope local service for integration with a test adapter."""
from __future__ import annotations

import argparse
from contextlib import closing
import os
from pathlib import Path
import signal
import sqlite3

from .access import bind_local
from .app import Application
from .contracts import Scope, encode, identifier
from .gateway import LocalGateway
from .providers import provider_for
from .service import workers


def main():
    parser = argparse.ArgumentParser(description="Run the isolated V3 development gateway on 127.0.0.1")
    parser.add_argument("--data", type=Path, required=True, help="dedicated development directory")
    parser.add_argument("--account", required=True)
    parser.add_argument("--kind", choices=("group", "dm"), default="group")
    parser.add_argument("--peer", required=True)
    parser.add_argument("--device", required=True)
    parser.add_argument("--member", required=True, help="initial test member with schedule and report rights")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--model", required=True)
    parser.add_argument("--vision", action="store_true", help="opt in to multimodal inputs on a vision-capable model")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--base-url", help="Chat Completions API base URL")
    group.add_argument("--codex-auth", type=Path, help="explicit provider auth path")
    args = parser.parse_args()
    token = os.environ.get("WECHAT_V3_ADAPTER_TOKEN", "")
    if not 32 <= len(token.strip()) <= 256 or not token.isascii() or not token.isprintable():
        parser.error("Set WECHAT_V3_ADAPTER_TOKEN to a private random token (32 to 256 ASCII characters)")
    if not 0 <= args.port <= 65535:
        parser.error("invalid port")
    try:
        if args.vision:
            try:
                from PIL import Image  # noqa: F401
            except ImportError:
                parser.error("vision requires Pillow")
        scope = Scope(args.account, args.kind, args.peer)
        identifier(args.member)
        identifier(args.device)
        with closing(provider_for(args)) as provider, closing(Application(args.data, provider=provider)) as app:
            provider.supports_vision = args.vision
            with LocalGateway(app, scope, args.device, token, port=args.port) as server:
                bind_local(app.store, scope, args.member, vision=args.vision)
                with workers(app, scope):
                    print(encode({"endpoint": f"http://127.0.0.1:{server.server_port}"}), flush=True)
                    server.serve_forever(poll_interval=0.2)
    except (ValueError, OSError, sqlite3.Error):
        parser.error("Unable to start V3 service, check data binding, port and provider configuration")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    main()
