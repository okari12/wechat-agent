"""Distinguish reachability, read position and write access. No native SDK."""
import json

import pytest

from evals.v3.scenarios import MONTHLY
from wechat_agent.v3.delivery.device import Device

from .http_support import event, running_gateway
from .support import ALICE, MONTH, ROOM, ask


def beat(instance="a"*32, **changes):
    return {"protocol": 3, "instance": instance, "read": "ok", "desktop": "ready",
            "pending": 0, "blocked": 0, "receipts": 0, "rejected": 0, **changes}


def register(client, instance="a"*32, **changes):
    response = client.post("heartbeat", json=beat(instance, **changes))
    assert response.status_code == 200
    result = response.json()
    client.headers["X-V3-Lease"] = result["lease"]
    return result["lease"]


def test_live_device_is_not_the_same_as_ready_desktop(rig):
    run = ask(rig, "m", MONTHLY, MONTH)
    assert not rig.app.device_status(ROOM, "desk")["fresh"]
    with running_gateway(rig.app, register=False) as client:
        for path, body in (("events", event(rig)), ("outbox/claim", {"ready": True})):
            assert client.post(path, json=body).status_code == 409
        first = register(client, desktop="draft", pending=2, receipts=3)
        status = rig.app.device_status(ROOM, "desk")
        assert status["fresh"] and status["receiving"] and not status["ready"]
        assert status["pending"] == 2 and status["receipts"] == 3 and status["desktop"] == "draft"
        assert first not in json.dumps(status) and MONTHLY not in json.dumps(status)
        assert client.post("outbox/claim", json={"ready": True}).json()["packet"] is None
        assert register(client, read="wrong_account") == first
        assert not rig.app.device_status(ROOM, "desk")["receiving"]
        assert client.post("events", json=event(rig)).status_code == 409
        assert register(client) == first
        assert client.post("outbox/claim", json={"ready": True}).json()["packet"]["number"] == 1
        assert rig.app.status(ROOM, ALICE, run)["delivery"] == ["leased"]
        rig.now[0] += 31_000
        stale = rig.app.device_status(ROOM, "desk")
        assert not stale["fresh"] and not stale["ready"] and not stale["receiving"]


def test_stale_instance_cannot_send_or_block_a_new_device(rig):
    ask(rig, "m", MONTHLY, MONTH)
    with running_gateway(rig.app, register=False) as client:
        old = register(client)
        assert client.post("heartbeat", json=beat("b"*32)).status_code == 409
        pkt = client.post("outbox/claim", json={"ready": True}).json()["packet"]
        rig.now[0] += 31_000
        assert client.post("outbox/begin", json={"attempt": pkt["attempt"]}).status_code == 409
        new = register(client, "b"*32)
        assert old != new
        assert client.post("heartbeat", json=beat()).status_code == 409
        assert not client.post("outbox/begin", json={"attempt": pkt["attempt"]}).json()["permit"]
        assert client.post("events", headers={"X-V3-Lease": old}, json=event(rig)).status_code == 409
        rig.now[0] += 31_000
        register(client, "b"*32)
        retry = client.post("outbox/claim", json={"ready": True}).json()["packet"]
        assert retry["number"] == 2
        assert client.post("outbox/begin", json={"attempt": retry["attempt"]}).json()["permit"]
        rig.now[0] += 31_000
        assert client.post("outbox/receipt", json={"attempt": retry["attempt"], "result": "confirmed"}
                           ).json() == {"state": "confirmed"}


def test_recheck_desktop_status_at_begin(rig):
    ask(rig, "m", MONTHLY, MONTH)
    with running_gateway(rig.app, register=False) as client:
        register(client)
        pkt = client.post("outbox/claim", json={"ready": True}).json()["packet"]
        register(client, desktop="receive_only")
        assert not client.post("outbox/begin", json={"attempt": pkt["attempt"]}).json()["permit"]


@pytest.mark.parametrize("changes", [
    {"protocol": 2}, {"protocol": True}, {"instance": "not_an_instance"}, {"desktop": "任意正文"},
    {"read": None}, {"pending": True}, {"receipts": -7}, {"secret": "arbitrary"}, {"blocked": 2**80},
])
def test_rejects_unbounded_incompatible_or_private_metadata(rig, changes):
    with running_gateway(rig.app, register=False) as client:
        assert client.post("heartbeat", json=beat(**changes)).status_code == 400
        assert not rig.app.device_status(ROOM, "desk")["fresh"]


def test_device_can_register_without_an_existing_session(rig, tmp_path):
    with (
        running_gateway(rig.app, register=False) as client,
        Device(tmp_path, client, ROOM, "desk") as device,
    ):
        device.heartbeat(read="ok", desktop="ready", rejected=0)
        device.heartbeat(read="ok", desktop="unfocused", rejected=1)
        data = rig.app.device_status(ROOM, "desk")
        assert data["rejected"] == 1 and data["desktop"] == "unfocused"
        assert device.poll(lambda: True, lambda p: pytest.fail("unexpected send")) is None
