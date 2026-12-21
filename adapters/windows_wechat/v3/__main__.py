"""Explicit Windows integration. Default check never advances a cursor or contacts a model."""
from __future__ import annotations

import argparse
import os
import signal
import sys
from contextlib import ExitStack
from pathlib import Path
from threading import Event

from wechat_agent.v3.contracts import Rejected, Scope, encode, identifier
from wechat_agent.v3.delivery.device import Device

from .bridge import Bridge, client_for
from .groups import Groups
from .native import connect, create_desktop, enable_voice, export_factory, voice_factory


def notify(state):
    print(encode(state), flush=True)


def _prepare(desktop, args):
    desktop.original_enabled = (args.original_image or bool(args.staging_chat)) and callable(getattr(desktop.gui, "send_image", None))
    desktop.staging_chat = "文件传输助手" if args.staging_chat and desktop.original_enabled else ""
    if args.native_addressing:
        desktop.address_enabled = getattr(desktop, "controls", None) is not None
    desktop.video_enabled = args.video and callable(getattr(desktop.gui, "send_file", None))
    desktop.file_enabled = args.file_output and callable(getattr(desktop.gui, "send_file", None))
    enable_voice(desktop, args.data, enabled=args.voice_output)
    if desktop.recording_unresolved:
        notify({"voice": "recording_unresolved"})
    elif args.voice_output and not desktop.play_voice:
        notify({"voice": "driver_unavailable"})
    return desktop


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False, description="V3 desktop adapter for explicitly enabled groups")
    parser.add_argument("--mode", choices=["check", "receive", "duplex"], default="check")
    parser.add_argument("--file-output", action="store_true", help="allow verified document delivery")
    parser.add_argument("--original-image", action="store_true", help="submit checked original image files")
    parser.add_argument("--staging-chat", choices=("文件传输助手", "filehelper"), help="enable merged cards through File Transfer")
    parser.add_argument("--native-addressing", action="store_true", help="enable native quote and mention controls")
    parser.add_argument("--video", action="store_true", help="allow verified MP4 delivery in duplex mode")
    parser.add_argument("--voice-input", action="store_true", help="export requested local voice clips")
    parser.add_argument("--voice-output", action="store_true", help="allow native recording via VB-CABLE")
    parser.add_argument("--media", choices=("off", "files", "preview"), default="off")
    parser.add_argument("--account", required=True)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--peer")
    target.add_argument("--group-directory", action="store_true")
    parser.add_argument("--auto-switch", action="store_true",
                        help="open verified groups with pending work in the foreground duplex window")
    parser.add_argument("--title")
    parser.add_argument("--device")
    parser.add_argument("--endpoint")
    parser.add_argument("--ca", type=Path)
    parser.add_argument("--data", type=Path)
    argv = sys.argv[1:] if argv is None else argv
    args = parser.parse_args(argv)
    if (args.staging_chat or args.original_image or args.native_addressing) and args.mode != "duplex":
        parser.error("native delivery requires duplex")
    if args.auto_switch and not ("--auto-switch" in argv and args.group_directory and args.mode == "duplex"):
        parser.error("--auto-switch requires --group-directory --mode duplex")
    if args.group_directory:
        if args.mode == "check" or args.title is not None:
            parser.error("group directory requires receive or duplex without --title")
    elif not args.title:
        parser.error("--peer requires --title")
    if args.mode == "check" and args.voice_input:
        parser.error("check does not transfer voice clips")
    if args.file_output and args.mode != "duplex":
        parser.error("file output requires duplex")
    if args.video and args.mode != "duplex":
        parser.error("video output requires duplex")
    if args.voice_output and args.mode != "duplex":
        parser.error("voice output requires duplex")
    if args.media == "preview" and args.mode != "duplex":
        parser.error("preview needs the foreground duplex desktop")
    if args.mode == "check" and args.media != "off":
        parser.error("check does not transfer attachments")
    try:
        scope = None if args.group_directory else Scope(args.account, "group", args.peer)
        if scope:
            identifier(args.title)
        identifier(args.account)
        with ExitStack() as stack:
            if args.mode != "check":
                if not args.device or not args.endpoint or not args.data:
                    parser.error("receive and duplex require --device, --endpoint and --data")
                identifier(args.device)
                token = os.environ.get("WECHAT_V3_ADAPTER_TOKEN", "")
                http = stack.enter_context(client_for(args.endpoint, token, ca=args.ca))
            if args.group_directory:
                chat, _ = stack.enter_context(connect(args.account, None, want_ui=False))

                def desktop_for(room, title):
                    return _prepare(create_desktop(chat, room, title), args)

                def export_for(title):
                    mode = "files" if not title and args.media == "preview" else args.media
                    return export_factory(mode, title)

                bridge = Groups(args.data, http, args.account, args.device, chat,
                                auto_switch=args.auto_switch,
                                desktop=desktop_for if args.mode == "duplex" else None,
                                export=export_for, voice=voice_factory if args.voice_input else None)
                bridge.run(Event(), notify=notify)
                return
            chat, desktop = stack.enter_context(connect(scope, args.title, want_ui=args.mode != "receive"))
            if args.mode == "check":
                notify({"desktop": desktop.state()})
                return
            device = stack.enter_context(Device(args.data, http, scope, args.device))
            if desktop is not None:
                _prepare(desktop, args)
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
