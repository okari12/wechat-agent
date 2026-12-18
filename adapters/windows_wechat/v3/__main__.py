"""Explicit Windows integration. Default check never advances a cursor or contacts a model."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import signal
from threading import Event

from wechat_agent.v3.contracts import Rejected, Scope, encode, identifier
from wechat_agent.v3.device import Device
from .bridge import Bridge, client_for
from .native import connect, enable_voice, export_factory, voice_factory


def notify(state):
    print(encode(state), flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="V3 desktop adapter for one named test group")
    parser.add_argument("--mode", choices=["check", "receive", "duplex"], default="check")
    parser.add_argument("--video", action="store_true", help="allow verified MP4 delivery in duplex mode")
    parser.add_argument("--voice-input", action="store_true", help="export requested local voice clips")
    parser.add_argument("--voice-output", action="store_true", help="allow native recording via VB-CABLE")
    parser.add_argument("--media", choices=("off", "files", "preview"), default="off")
    parser.add_argument("--account", required=True)
    parser.add_argument("--peer", required=True)
    parser.add_argument("--title", required=True)
    parser.add_argument("--device")
    parser.add_argument("--endpoint")
    parser.add_argument("--ca", type=Path)
    parser.add_argument("--data", type=Path)
    args = parser.parse_args(argv)
    if args.mode == "check" and args.voice_input:
        parser.error("check does not transfer voice clips")
    if args.video and args.mode != "duplex":
        parser.error("video output requires duplex")
    if args.voice_output and args.mode != "duplex":
        parser.error("voice output requires duplex")
    if args.media == "preview" and args.mode != "duplex":
        parser.error("preview needs the foreground duplex desktop")
    if args.mode == "check" and args.media != "off":
        parser.error("check does not transfer attachments")
    try:
        scope = Scope(args.account, "group", args.peer)
        identifier(args.title)
        with ExitStack() as stack:
            if args.mode != "check":
                if not args.device or not args.endpoint or not args.data:
                    parser.error("receive and duplex require --device, --endpoint and --data")
                identifier(args.device)
                token = os.environ.get("WECHAT_V3_ADAPTER_TOKEN", "")
                http = stack.enter_context(client_for(args.endpoint, token, ca=args.ca))
            chat, desktop = stack.enter_context(connect(scope, args.title, want_ui=args.mode != "receive"))
            if args.mode == "check":
                notify({"desktop": desktop.state()})
                return
            device = stack.enter_context(Device(args.data, http, scope, args.device))
            if desktop is not None:
                desktop.video_enabled = args.video and callable(getattr(desktop.gui, "send_file", None))
                enable_voice(desktop, args.data, enabled=args.voice_output)
                if desktop.recording_unresolved:
                    notify({"voice": "recording_unresolved"})
                elif args.voice_output and not desktop.play_voice:
                    notify({"voice": "driver_unavailable"})
            bridge = Bridge(device, chat, desktop, export_factory=export_factory(args.media, args.title),
                            voice_factory=voice_factory if args.voice_input else None)
            bridge.run(Event(), notify=notify)
    except Rejected as exc:
        parser.error(str(exc))
    except (ImportError, ValueError, OSError):
        parser.error("Adapter startup failed. Check SDK, account binding, desktop, endpoint and token")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    main()
