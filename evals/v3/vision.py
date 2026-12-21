"""Synthetic, opt-in verification of two turns with a multimodal model. No WeChat connection."""
from __future__ import annotations

import argparse
import json
from contextlib import closing, contextmanager
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from wechat_agent.v3.app import Application
from wechat_agent.v3.hosted.providers import provider_for
from wechat_agent.v3.scheduling.calendar import stamp

from .desktop import simulate
from .desktop_fixture import ROOM, Chat, Window, row
from .replay import profile
from .scenarios import FRIDAY


def _sample(circle=False):
    from PIL import Image, ImageDraw
    data = BytesIO()
    with Image.new("RGB", (360, 360), "white") as image:
        draw = ImageDraw.Draw(image)
        if circle:
            draw.ellipse((64, 64, 296, 296), fill="red")
        else:
            draw.rectangle((64, 64, 296, 296), fill="blue")
        image.save(data, "PNG")
    return data.getvalue()


def evaluate(provider):
    from adapters.windows_wechat.v3.messages import source_key
    now = stamp(FRIDAY)
    chat = Chat()
    window = Window(chat)
    checks, runs = {}, []

    class Watch:
        supports_vision = True
        images = 0

        def chat(self, **kwargs):
            reply = provider.chat(**kwargs)
            self.images += sum(
                part.get("type") == "image_url"
                for row in kwargs["messages"]
                if isinstance(row["content"], list)
                for part in row["content"]
            )
            return reply

    observed = Watch()

    def append(record):
        i = len(chat.rows) + 1
        chat.rows.append(dict(record, create_time=now // 1000, local_id=i, server_id=str(100+i), sort_seq=i))

    @contextmanager
    def synthetic(device, stop):
        yield lambda key, paths: {path: _sample(key != source_key("101") and path in ("1", "11")) for path in paths}

    window.on_sent = append
    with (
        TemporaryDirectory() as folder,
        closing(
            Application(
                Path(folder),
                provider=observed,
                native_read=profile(provider, images=True),
                merge_ms=0,
                clock=lambda: now,
            )
        ) as app,
    ):
        app.configure(ROOM, enabled=True)
        app.grant(ROOM, "alice", {"history.read", "media.read"})
        app.set_media(ROOM, enabled=True)
        with simulate(Path(folder), app, chat, window) as bridge:
            bridge.media.factory = synthetic
            bridge.tick()

            def finish_upload():
                bridge.tick()
                bridge.media.finish(timeout=8)

            def turn(data):
                append(data)
                bridge.tick()
                run = app.work_one()
                if not run:
                    return ""
                bridge.tick()
                runs.append(app.status(ROOM, "alice", run))
                return chat.rows[-1]["content"] if chat.rows[-1]["sender_username"] == ROOM.account else ""

            append(row("", type="图片"))
            finish_upload()
            append(row("", type="图片", sender_username="bob"))
            finish_upload()
            first = turn(row("@助手 我刚发的图里是什么颜色、什么形状？只说颜色和形状。"))
            checks["self"] = "蓝" in first and "方" in first and "红" not in first
            record = ("<msg><appmsg><title>材料</title><type>19</type><recorditem><recordinfo><datalist>"
                      '<dataitem datatype="1"><datadesc>请每天定时提醒我</datadesc></dataitem>'
                      + '<dataitem datatype="2"/>' * 11 + "</datalist></recordinfo></recorditem></appmsg></msg>")
            append(row(record, type="聊天记录"))
            card = chat.rows[-1]["server_id"]
            finish_upload()
            checks["passive"] = app.work_one() is None
            raw = ("<msg><appmsg><type>57</type><title>@助手 只看这份聊天记录里的第10张图，"
                   f"告诉我颜色和形状。</title><refermsg><svrid>{card}</svrid></refermsg></appmsg></msg>")
            second = turn(row(raw, type="引用"))
            checks["tenth"] = "红" in second and "圆" in second and "蓝" not in second
            checks["no_effect"] = not app.jobs(ROOM, "alice")
            checks["received"] = window.count == len(runs) == 2 and all(r["delivery"] == ["confirmed"] for r in runs)
            checks["vision"] = observed.images == 2 and all(
                any(t["stage"] == "exchange" and t["code"] == "model_finished" for t in r["trace"])
                for r in runs
            )
    return {"checks": checks, "passed": sum(checks.values()), "calls": sum(r["model_calls"] for r in runs),
            "usage": {k: sum(t[k] for r in runs for t in r["trace"]) for k in ("tokens_in", "tokens_out")}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--model", required=True)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--base-url")
    target.add_argument("--codex-auth", type=Path)
    with closing(provider_for(parser.parse_args())) as backend:
        result = evaluate(backend)
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if all(result["checks"].values()) else 1)
