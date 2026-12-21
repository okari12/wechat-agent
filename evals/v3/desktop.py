"""Evaluate a real provider against synthetic desktop rows. No real WeChat session."""
from __future__ import annotations

import argparse
import json
import secrets
from contextlib import closing, contextmanager
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from adapters.windows_wechat.v3.bridge import Bridge, client_for
from adapters.windows_wechat.v3.desktop import Desktop
from wechat_agent.v3.app import Application
from wechat_agent.v3.delivery.device import Device
from wechat_agent.v3.delivery.gateway import LocalGateway
from wechat_agent.v3.hosted.providers import provider_for
from wechat_agent.v3.scheduling.calendar import stamp

from .desktop_fixture import ROOM, Chat, Window, row
from .replay import profile
from .scenarios import DATA, FRIDAY, MONDAY


@contextmanager
def simulate(root, app, chat, window):
    token = secrets.token_urlsafe(32)
    with LocalGateway(app, ROOM, "desk", token, port=0) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            with client_for(f"http://127.0.0.1:{server.server_port}", token) as http, Device(
                root / "device", http, ROOM, "desk"
            ) as device:
                desktop = Desktop(chat, window, ROOM, chat.name, active=lambda _: window.active,
                                  gate=lambda: None, settle=lambda: None, timeout=0)
                with closing(Bridge(device, chat, desktop)) as bridge:
                    yield bridge
        finally:
            server.shutdown()
            thread.join()


def evaluate(provider, *, png=None):
    if png is not None and png.exists():
        raise FileExistsError("choose a new output path")
    now = stamp(FRIDAY - timedelta(hours=1))
    chat = Chat()
    chat.members.extend({"username": "author-" + author, "room_nick": author} for author in "甲乙丙丁")
    window = Window(chat)

    def append(record):
        i = len(chat.rows) + 1
        chat.rows.append({**record, "local_id": i, "server_id": str(10000 + i), "sort_seq": i})

    window.on_sent = append
    with (
        TemporaryDirectory() as folder,
        closing(
            Application(
                Path(folder), provider=provider, native_read=profile(provider), merge_ms=0, clock=lambda: now
            )
        ) as app,
    ):
        app.configure(ROOM, enabled=True)
        app.grant(ROOM, "alice", {"history.read"})
        stats, checks = [], {}
        with simulate(Path(folder), app, chat, window) as bridge:
            bridge.tick()

            def turn(record):
                append(record)
                bridge.tick()
                run = app.work_one()
                if run is None:
                    return {}
                bridge.tick()
                stats.append(app.status(ROOM, "alice", run))
                return app.report(ROOM, run) or {}

            for index, (day, hour, actor, text) in enumerate(DATA):
                when = MONDAY + timedelta(days=day, hours=hour, minutes=index)
                append(row(text, sender_username="author-" + actor, create_time=int(when.timestamp())))
            checks["history"] = bridge.tick()["uploaded"] == len(DATA) and app.work_one() is None
            report = turn(row("@助手 帮我回顾上周，结尾单列待办，先发文字版", create_time=now // 1000))
            topics = report.get("topics", [])
            checks["topics"] = (report.get("total") == len(DATA) and report.get("people") == 4
                                and bool(topics) and all(t["sources"] for t in topics))
            checks["full_period"] = (bool(topics) and min(t["first_at"] for t in topics)
                                     < stamp(MONDAY + timedelta(days=2)) and max(t["last_at"] for t in topics)
                                     >= stamp(MONDAY + timedelta(days=5)))
            checks["todo"] = bool(topics) and topics[-1]["kind"] == "todo"
            checks["text_reply"] = window.count == 1 and not window.png and bool(report)
            # Force the explicit native reference to do the work. Implicit recency has expired.
            now += 31 * 60_000
            raw = ("<msg><appmsg><type>57</type><title>把这份内容做成长图</title><refermsg>"
                   f"<svrid>{chat.rows[-1]['server_id']}</svrid></refermsg></appmsg></msg>")
            derived = turn(row(raw, type="文件/链接/卡片", create_time=now // 1000))
            checks["image_reply"] = window.count == 2 and window.png.startswith(b"\x89PNG\r\n\x1a\n")
            checks["receipts"] = len(stats) == 2 and all(t["delivery"] == ["confirmed"] for t in stats)
            checks["reuse"] = (derived == report and bool(report) and len(stats) == 2
                               and stats[1]["reason"] == "render"
                               and not any(e["stage"] == "analysis" for e in stats[1]["trace"]))
            checks["no_echo"] = bridge.tick()["uploaded"] == 0 and app.work_one() is None
        if png is not None and checks["image_reply"]:
            with png.open("xb") as out:
                out.write(window.png)
        return {"checks": checks, "passed": sum(checks.values()), "messages": report.get("total", 0),
                "topics": len(topics), "quotes": len(report.get("quotes", [])), "png_bytes": len(window.png),
                "calls": sum(t["model_calls"] for t in stats),
                "usage": {field: sum(e[field] for t in stats for e in t["trace"])
                          for field in ("tokens_in", "tokens_out")}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--png", type=Path)
    endpoint = parser.add_mutually_exclusive_group(required=True)
    endpoint.add_argument("--base-url")
    endpoint.add_argument("--codex-auth", type=Path)
    args = parser.parse_args()
    with closing(provider_for(args)) as provider:
        result = evaluate(provider, png=args.png)
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if all(result["checks"].values()) else 1)
