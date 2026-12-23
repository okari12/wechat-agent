"""Opt-in local service for a bound test adapter."""
from __future__ import annotations

import argparse
import os
import signal
import sqlite3
from contextlib import closing
from pathlib import Path

from .app import Application
from .console import start as console
from .contracts import Scope, encode, identifier
from .delivery.gateway import LocalGateway
from .hosted.providers import NativeRead, fast_for, provider_for, speech_for
from .policy import metering
from .policy.access import bind_local
from .policy.budget import Budget
from .service import workers
from .sites import NAMES, configured
from .sites.profiles import LocalRecognizer
from .sites.services import Sources
from .web.reader import PublicReader


def verified_devices(args):
    grants = set()
    for entry in args.verified_device:
        device, sep, peer = entry.partition(":")
        peer = peer if sep else args.peer
        if (device != args.device or args.kind != "group" or not peer
                or (args.peer and args.peer != peer) or not peer.endswith("@chatroom")):
            raise ValueError("invalid_verified_device")
        scope = Scope(args.account, "group", peer)
        grants.update((scope.key, device, fmt) for fmt in ("original_image", "forward_bundle"))
    return grants


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False, description="Run the isolated V3 development gateway on 127.0.0.1")
    parser.add_argument("--data", type=Path, required=True, help="dedicated development directory")
    parser.add_argument("--account", required=True)
    parser.add_argument("--kind", choices=("group", "dm"), default="group")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--peer")
    target.add_argument("--group-directory", action="store_true", help="discover groups for owner activation")
    parser.add_argument("--device", required=True)
    parser.add_argument("--verified-device", action="append", default=[], metavar="DEVICE[:PEER]",
                        help="allow original media for this device and group only. Repeat with :PEER in directory mode")
    parser.add_argument("--member", help="initial test member with schedule and report rights")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--connection-limit", type=int,
                        help="shared per-process generation slots for chat and share workers")
    parser.add_argument("--chat-workers", type=int, default=2, help="concurrent ordinary chat workers")
    parser.add_argument("--model", required=True)
    parser.add_argument("--fast-base-url", help="optional short decisions endpoint (WECHAT_V3_FAST_KEY)")
    parser.add_argument("--fast-model", help="Chat Completions model for short, tool-free decisions")
    parser.add_argument("--fast-model-pricing", type=Path, help="optional rates for the second model")
    parser.add_argument("--fast-verified-output-limit", action="store_true",
                        help="operator verified that the fast endpoint enforces the output cap")
    parser.add_argument("--model-pricing", type=Path, help="operator-supplied price and daily limits JSON")
    parser.add_argument("--image-service", type=Path,
                        help="verified image route and per-day quotas JSON, requires opt-in and member grants")
    parser.add_argument("--verified-output-limit", action="store_true",
                        help="the configured connection has been checked to enforce the response token limit")
    parser.add_argument("--charts", action="store_true", help="allow the initial member to plot their own figures")
    parser.add_argument("--voice-input", action="store_true", help="allow transcription of requested clips")
    parser.add_argument("--voice-output", action="store_true", help="allow speech synthesis")
    parser.add_argument("--vision", action="store_true", help="opt in to multimodal inputs on a vision-capable model")
    parser.add_argument("--history-encoder", type=Path,
                        help="local BGE model directory, requires v3-recall and per-group opt-in")
    parser.add_argument("--history-reranker", type=Path,
                        help="local BGE pair scorer for the best visible candidates, requires --history-encoder")
    parser.add_argument("--grounded-memory", action="store_true",
                        help="enable consent-based scoped memory on a new rehearsal store")
    parser.add_argument("--illustrations", action="store_true",
                        help="enable cartoon previews on a vision-capable connection without granting chat media access")
    parser.add_argument("--heavy-seconds", type=int, default=300, help="total heavy task budget including queue time")
    parser.add_argument("--files", action="store_true", help="group file access for a new rehearsal group")
    parser.add_argument("--workspace", action="store_true", help="use the prebuilt local Docker image with --sandbox")
    parser.add_argument("--workspace-workers", type=int, default=1, choices=range(1, 5))
    parser.add_argument("--sandbox", action="store_true",
                        help="enable isolated Monty calculations for a new test member (requires v3-sandbox)")
    parser.add_argument("--native-read", action="store_true",
                        help="use native function calls for bounded reads and selection of reviewed attachments")
    parser.add_argument("--native-effort", action="store_true",
                        help="connection accepts low and medium reasoning effort for native reads")
    parser.add_argument("--native-actions", action="store_true",
                        help="add authorized schedule, preference, group report, chart, sticker and voice actions")
    parser.add_argument("--chat-continuation",action="store_true",
                        help="replay reasoning_content only within tool turns on the selected Chat connection")
    parser.add_argument("--public-source", action="append", choices=("x", "twitterapi_io", "tavily", "searxng"), default=[],
                        help="opt in to a public read source, with separate request quotas")
    parser.add_argument("--source-daily", type=int, default=0)
    parser.add_argument("--source-per-scope", type=int, default=0)
    parser.add_argument("--account-ocr",type=Path,
                        help="absolute path to the trusted local account recognizer, for explicitly requested X profiles")
    parser.add_argument("--share-media", action="store_true", help="allow public share images and videos")
    parser.add_argument("--web", action="store_true", help="explicitly enable public URL reads")
    parser.add_argument("--site", choices=NAMES, action="append", default=[],
                        help="opt in to one registered site adapter (repeat for multiple sites)")
    parser.add_argument("--mcp-config", type=Path, help="trusted MCP server and exact group/tool allowlist JSON")
    parser.add_argument("--public-browser", action="store_true", help="allow isolated public rendering for authorized group requests")
    parser.add_argument("--search", action="store_true", help="allow public search using explicit query text")
    parser.add_argument("--public-recovery", action="store_true", help="allow same-article index lookup after an access wall")
    parser.add_argument("--auto-share", action="store_true", help="initial group only, process single shares automatically")

    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--base-url", help="Chat Completions API base URL")
    group.add_argument("--codex-auth", type=Path, help="explicit provider auth path")
    args = parser.parse_args()
    if args.connection_limit is not None and args.connection_limit < 1:
        parser.error("--connection-limit must be positive")
    if args.chat_workers < 1:
        parser.error("--chat-workers must be positive")
    illustrator = None
    if args.grounded_memory and not (args.native_read and args.native_actions):
        parser.error("--grounded-memory requires --native-read --native-actions")
    if args.illustrations:
        if not (args.native_actions and args.native_read):
            parser.error("--illustrations requires --native-read --native-actions")
        from .illustration.render import Illustrator
        from .reporting.render import typeface
        try:
            typeface()(20)
        except (ImportError, ValueError, OSError):
            parser.error("--illustrations requires Pillow and a CJK font")
        illustrator = Illustrator()
    history_encoder = None
    if args.history_reranker and not args.history_encoder:
        parser.error("--history-reranker requires --history-encoder")
    if args.history_encoder:
        if not args.native_read:
            parser.error("--history-encoder requires --native-read")
        from .recollection.encoder import LocalEncoder
        from .recollection.reranker import LocalReranker
        try:
            scorer = LocalReranker(args.history_reranker) if args.history_reranker else None
            history_encoder = LocalEncoder(args.history_encoder, reranker=scorer)
        except (ValueError, ImportError, OSError, RuntimeError):
            parser.error("Check the pinned local encoder and reranker files and the v3-recall extra")
    if not 1 <= args.heavy_seconds <= 86400:
        parser.error("--heavy-seconds must be between 1 and 86400")
    if args.files and not args.native_read:
        parser.error("--files requires --native-read")
    if args.workspace and not args.sandbox:
        parser.error("--workspace requires --sandbox")
    sandbox = None
    if args.sandbox:
        if not args.native_read:
            parser.error("--sandbox requires --native-read")
        from .workbench.backend import MontyBackend
        try:
            sandbox = MontyBackend.installed()
        except ValueError:
            parser.error("Install the v3-sandbox extra under Python 3.11+ to enable isolated calculations")
        if args.workspace:
            from .workbench.container import DockerBackend
            try:
                sandbox = DockerBackend.installed(sandbox, args.workspace_workers)
            except ValueError:
                parser.error("--workspace requires local Docker with a prebuilt wechat-v3-workspace:1 image")
    if args.public_source and not (args.native_read and args.web and args.search):
        parser.error("--public-source requires --native-read --web --search")
    if args.public_recovery and not (args.native_read and args.web and args.search):
        parser.error("--public-recovery requires --native-read --web --search")
    if args.account_ocr and not ({"x", "twitterapi_io"}.intersection(args.public_source) and args.vision):
        parser.error("--account-ocr requires an X source and --vision")
    try:
        ports = Sources.configured(args.public_source, args.source_daily, args.source_per_scope,
                                   recognizer=LocalRecognizer(args.account_ocr) if args.account_ocr else None)
    except ValueError:
        parser.error("Check source credentials, local endpoint addresses, local helper and positive --source-daily / --source-per-scope limits")
    if args.native_effort and not args.native_read:
        parser.error("--native-effort requires --native-read")
    if args.native_actions and not args.native_read:
        parser.error("--native-actions requires --native-read")
    if args.chat_continuation and not (args.native_read and args.base_url):
        parser.error("--chat-continuation requires --native-read --base-url")
    native = (NativeRead("responses" if args.codex_auth else "chat", args.model, args.vision or args.illustrations,
                         args.native_effort, args.base_url or "",actions=args.native_actions,
                         chat_continuation=args.chat_continuation) if args.native_read else None)
    mcp = None
    if args.mcp_config:
        if not native:
            parser.error("--mcp-config requires --native-read")
        from .mcp import Mount
        try:
            mcp = Mount(args.mcp_config)
        except ValueError:
            parser.error("invalid MCP configuration or missing dedicated environment variable")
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
    if args.share_media and not (args.web and args.vision):
        parser.error("--share-media requires --web and --vision")
    if args.auto_share and not args.native_read:
        parser.error("--auto-share requires --native-read")
    if args.kind != "group" and args.auto_share:
        parser.error("--auto-share requires a group")
    token = os.environ.get("WECHAT_V3_ADAPTER_TOKEN", "")
    if not 32 <= len(token.strip()) <= 256 or not token.isascii() or not token.isprintable():
        parser.error("Set WECHAT_V3_ADAPTER_TOKEN to a private random token (32 to 256 ASCII characters)")
    if not 0 <= args.port <= 65535:
        parser.error("invalid port")
    try:
        budget = Budget(rates=metering.load(args.model_pricing, args.model), heavy_ms=args.heavy_seconds * 1000)
    except (OSError, ValueError, ArithmeticError, RecursionError):
        parser.error("Check --model-pricing rates, limits and selected model")
    if (budget.rates.global_daily_nano or budget.rates.scope_daily_nano) and not args.verified_output_limit:
        parser.error("Daily monetary limits require --verified-output-limit")
    if args.image_service:
        from .hosted.image_setup import configured as configure_images
        try:
            native = configure_images(native, budget.rates, args.image_service)
        except (ValueError, OSError, ArithmeticError, RecursionError):
            parser.error("Check --image-service model, key, approval, quotas and vision / native actions")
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
        with (closing(provider_for(args)) as provider, fast_for(args) as fast,
              speech_for(args.voice_input, args.voice_output) as speech,
              closing(Application(args.data, provider=provider, fast_provider=fast, budget=budget, speech_service=speech,
                                  native_read=native, sandbox=sandbox, illustrator=illustrator,
                                  history_encoder=history_encoder, mcp=mcp, verified_original_devices=verified_devices(args))) as app):
            provider.supports_vision = args.vision or args.illustrations
            provider.verified_output_limit = args.verified_output_limit
            if args.web:
                app.web = PublicReader(allow_browser=args.public_browser, allow_search=args.search,
                                       allow_recovery=args.public_recovery,
                                       allow_media=args.share_media, sites=sites, ports=ports)
            account = args.account if args.group_directory else None
            with LocalGateway(app, scope, args.device, token, port=args.port, account=account) as server:
                if scope:
                    bind_local(app.store, scope, args.member, vision=args.vision, web=args.web,
                               auto=args.auto_share, browser=args.public_browser, search=args.search,
                               voice_input=args.voice_input, voice_output=args.voice_output, charts=args.charts,
                               share_media=args.share_media, sandbox=args.sandbox,
                               illustrations=args.illustrations, grounded_memory=args.grounded_memory, files=args.files)
                with workers(app, scope, args.chat_workers, args.connection_limit), closing(console(app)):
                    print(encode({"endpoint": f"http://127.0.0.1:{server.server_port}"}), flush=True)
                    server.serve_forever(poll_interval=0.2)
    except (ValueError, OSError, sqlite3.Error):
        parser.error("Unable to start V3 service, check data binding, port and provider configuration")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    main()
