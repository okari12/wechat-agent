"""Real local HTTP, V3 outbox, journal and Windows bridge. No native GUI or provider connection."""

from __future__ import annotations

import base64
import json
from hashlib import sha256

import httpx
import pytest

from adapters.windows_wechat.v3.bridge import Bridge
from adapters.windows_wechat.v3.desktop import Desktop
from evals.v3.desktop_fixture import ROOM, Chat, Window, row
from wechat_agent.v3.delivery.device import Device
from wechat_agent.v3.hosted.image_setup import configured
from wechat_agent.v3.hosted.openai_images import BASE
from wechat_agent.v3.hosted.providers import NativeRead
from wechat_agent.v3.media import vision

from .http_support import running_gateway
from .native_support import tools
from .support import ALICE
from .test_hosted_image import ALLOW, swatch
from .test_illustration import pick, preview
from .test_image_service import PLAN, TOPIC, native


def through_bridge(r, folder, png, prompt):
    app = r.app
    calls = []

    def respond(request):
        calls.append(request.url.path)
        assert json.loads(request.content)["input"] == prompt
        image = {
            "type": "image_generation_call",
            "status": "completed",
            "id": "synthetic",
            "result": base64.b64encode(png).decode(),
        }
        return httpx.Response(200, json=native(image))

    plan = folder / "plan.json"
    plan.write_text(json.dumps(PLAN))
    profile = NativeRead("chat", "sample", True, endpoint=BASE, actions=True)
    app.native_read = configured(profile, app.budget.rates, plan, transport=httpx.MockTransport(respond))
    app.configure(ROOM, enabled=True)
    app.set_skill(ROOM, "hosted_image", enabled=True)
    app.grant(ROOM, ALICE, {"images.create", "hosted.image"})
    chat = Chat()
    window = Window(chat)
    desktop = Desktop(
        chat,
        window,
        ROOM,
        chat.name,
        active=lambda _: window.active,
        gate=lambda: None,
        settle=lambda: None,
        timeout=0,
    )
    chat.rows.append(row("@助手 旧消息", sort_seq=1, server_id=5))
    window.on_sent = lambda item: chat.rows.append(
        dict(
            item,
            sort_seq=1100 + window.count,
            server_id=70 + window.count,
            local_id=120 + window.count,
            create_time=r.now[0] // 1000,
        )
    )
    with (
        running_gateway(app, register=False, scope=ROOM) as http,
        Device(folder / "desk", http, ROOM, "desk") as device,
    ):
        bridge = Bridge(device, chat, desktop)
        try:
            assert bridge.tick()["uploaded"] == 0
            chat.rows.append(
                row(
                    "@助手 请用付费生图生成一张" + prompt,
                    sort_seq=2,
                    server_id=60,
                    local_id=101,
                    create_time=r.now[0] // 1000,
                )
            )
            assert bridge.tick()["uploaded"] == 1
            r.model.replies = [
                tools(("a", "create_image", {"prompt": prompt})),
                ALLOW,
                preview(r),
                pick(r),
                "已选中",
            ]
            rid = app.work_one()
            assert calls == ["/v1/responses"]
            assert app.status(ROOM, ALICE, rid)["delivery"] == ["pending", "pending"]
            assert bridge.tick()["delivery"] == "confirmed"
            assert window.count == 1 and not window.png
            # Protect an edit made in the gap between the caption and the image.
            window.edit = "现有草稿"
            assert bridge.tick()["desktop"] == "draft" and window.count == 1
            assert window.edit == "现有草稿"
            window.edit = ""
            assert bridge.tick()["delivery"] == "confirmed"
            assert window.count == 2 and window.png == vision.normalized_png(png)
            assert window.file and not window.file.exists()
            assert bridge.tick()["uploaded"] == 0 and app.work_one() is None and window.count == 2
            receipts = app.status(ROOM, ALICE, rid)["delivery"]
            assert receipts == ["confirmed", "confirmed"]
            return {
                "real_loopback_http": True,
                "simulated_gui": True,
                "simulated_model": True,
                "mock_image_api": True,
                "sent_sha256": sha256(window.png).hexdigest(),
                "sent_bytes": len(window.png),
                "draft_preserved": True,
                "receipts": receipts,
                "calls": calls,
                "temporary_file_removed": True,
            }
        finally:
            bridge.close()


def test_image_brief_to_adapter_receipts_with_draft_and_no_echo(trial, tmp_path, monkeypatch):
    pytest.importorskip("PIL")
    monkeypatch.setenv("WECHAT_V3_MODEL_KEY", "dummy-loopback-only")
    through_bridge(trial, tmp_path, swatch(), TOPIC)
