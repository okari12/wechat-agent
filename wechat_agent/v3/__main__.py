"""Opt-in local service for a bound test adapter."""
from __future__ import annotations

import argparse
from contextlib import closing
import os
from pathlib import Path
import signal
import sqlite3

from . import metering
from .access import bind_local
from .budget import Budget
from .app import Application
from .console import start as console
from .contracts import Scope, encode, identifier
from .gateway import LocalGateway
from .providers import provider_for, speech_for
from .public_reader import PublicReader
from .service import workers
from .sites import NAMES, configured


def main():
    parser = argparse.ArgumentParser(description="Run the isolated V3 development gateway on 127.0.0.1")
    parser.add_argument("--data", type=Path, required=True, help="dedicated development directory")
    parser.add_argument("--account", required=True)
    parser.add_argument("--kind", choices=("group", "dm"), default="group")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--peer")
    target.add_argument("--group-directory", action="store_true", help="discover groups for owner activation")
    parser.add_argument("--device", required=True)
    parser.add_argument("--member", help="initial test member with schedule and report rights")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--model", required=True)
    parser.add_argument("--model-pricing", type=Path, help="operator-supplied price and daily limits JSON")
    parser.add_argument("--charts", action="store_true", help="allow the initial member to plot their own figures")
    parser.add_argument("--voice-input", action="store_true", help="allow transcription of requested clips")
    parser.add_argument("--voice-output", action="store_true", help="allow speech synthesis")
    parser.add_argument("--vision", action="store_true", help="opt in to multimodal inputs on a vision-capable model")
    parser.add_argument("--share-media", action="store_true", help="allow reviewed public share images and videos")
    parser.add_argument("--web", action="store_true", help="explicitly enable public URL reads")
    parser.add_argument("--site", choices=NAMES, action="append", default=[],
                        help="opt in to one registered site adapter (repeat for multiple sites)")
    parser.add_argument("--public-browser", action="store_true", help="allow isolated public rendering for supported sites")
    parser.add_argument("--search", action="store_true", help="allow public search using explicit query text")
    parser.add_argument("--auto-share", action="store_true", help="initial group only, process single shares automatically")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--base-url", help="Chat Completions API base URL")
    group.add_argument("--codex-auth", type=Path, help="explicit provider auth path")
    args = parser.parse_args()
    if args.group_directory:
        if args.kind != "group" or args.member is not None or args.auto_share or args.charts:
            parser.error("--group-directory cannot bootstrap a member, charts, auto-share or direct messages")
    elif not args.member:
        parser.error("--peer requires --member")
    if not args.web and (args.site or args.public_browser or args.search or args.auto_share):
        parser.error("--site, --public-browser, --search and --auto-share require --web")
    try:
        sites = configured(args.site)
    except ValueError:
        parser.error("specify each --site only once")
    if args.public_browser and not sites.supports_browser:
        parser.error("--public-browser requires a browser-capable --site")
    if args.share_media and not (args.web and args.vision):
        parser.error("--share-media requires --web and --vision")
    if args.kind != "group" and args.auto_share:
        parser.error("--auto-share requires a group")
    token = os.environ.get("WECHAT_V3_ADAPTER_TOKEN", "")
    if not 32 <= len(token.strip()) <= 256 or not token.isascii() or not token.isprintable():
        parser.error("Set WECHAT_V3_ADAPTER_TOKEN to a private random token (32 to 256 ASCII characters)")
    if not 0 <= args.port <= 65535:
        parser.error("invalid port")
    try:
        budget = Budget(rates=metering.load(args.model_pricing, args.model))
    except (OSError, ValueError, ArithmeticError, RecursionError):
        parser.error("Check --model-pricing rates, limits and selected model")
    try:
        if args.vision:
            try:
                from PIL import Image  # noqa: F401
            except ImportError:
                parser.error("vision requires Pillow")
        scope = None if args.group_directory else Scope(args.account, args.kind, args.peer)
        if scope:
            identifier(args.member)
        identifier(args.account)
        identifier(args.device)
        with (closing(provider_for(args)) as provider,
              speech_for(args.voice_input, args.voice_output) as speech,
              closing(Application(args.data, provider=provider, budget=budget, speech_service=speech)) as app):
            provider.supports_vision = args.vision
            if args.web:
                app.web = PublicReader(allow_browser=args.public_browser, allow_search=args.search,
                                       allow_media=args.share_media, sites=sites)
            account = args.account if args.group_directory else None
            with LocalGateway(app, scope, args.device, token, port=args.port, account=account) as server:
                if scope:
                    bind_local(app.store, scope, args.member, vision=args.vision, web=args.web,
                               auto=args.auto_share, browser=args.public_browser, search=args.search,
                               voice_input=args.voice_input, voice_output=args.voice_output, charts=args.charts,
                               share_media=args.share_media)
                with workers(app, scope), closing(console(app)):
                    print(encode({"endpoint": f"http://127.0.0.1:{server.server_port}"}), flush=True)
                    server.serve_forever(poll_interval=0.2)
    except (ValueError, OSError, sqlite3.Error):
        parser.error("Unable to start V3 service, check data binding, port and provider configuration")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    main()
