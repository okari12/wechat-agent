"""Byte framing, lease rechecks and crash recovery use the real local server."""
from dataclasses import asdict
from hashlib import sha256

import httpx
import pytest

from wechat_agent.v3.contracts import Message
from wechat_agent.v3.delivery.device import Device
from wechat_agent.v3.delivery.devices import FRESH_MS
from wechat_agent.v3.media.library import MAX_BYTES

from .http_support import running_gateway
from .support import ALICE, ROOM
from .test_media import photos as photos  # noqa: PLC0414 - shared pytest fixture
from .test_media import picture


def incoming(rig, key="photo"):
    return Message(key, ALICE, "[图片]", rig.now[0], kind="image")


def upload(client, ticket, data, **headers):
    return client.post("media", content=data, headers={
        "Content-Type": "application/octet-stream", "X-V3-Ticket": ticket,
        "X-V3-SHA256": sha256(data).hexdigest(), **headers,
    })


def test_metadata_then_authenticated_raw_upload_and_no_device_control_of_path(photos):
    rig = photos
    red = picture()
    with running_gateway(rig.app) as client:
        data = asdict(incoming(rig))
        result = client.post("events", json=data).json()
        assert result["run"] is None
        assert client.post("events", json=data).json() == result
        token = result["media"][0]["ticket"]
        assert upload(client, token, red, Authorization="invalid").status_code == 401
        assert upload(client, token, red, **{"X-V3-Binding": "wrong"}).status_code == 409
        assert upload(client, token, red, **{"X-V3-Lease": "wrong"}).status_code == 409
        assert upload(client, token, red, **{"X-V3-SHA256": "1"*64}).status_code == 400
        assert upload(client, token, red, **{"Content-Type": "text/html"}).status_code == 415
        assert upload(client, "../other", red).status_code == 400
        assert upload(client, token, b"bad image").status_code == 400
        assert upload(client, token, b"x"*(MAX_BYTES+1)).status_code == 413
        assert upload(client, token, red).json() == {"state": "ready"}
        assert upload(client, token, red).json() == {"state": "ready"}
        assert upload(client, token, picture("blue")).status_code == 409
        assert client.post("events", json=data).json().get("media", []) == []
        assert client.post("media/pending", json={"source": "photo"}).json() == {"media": []}
        assert client.post("media/unavailable", json={"ticket": token}).json() == {"state": "ready"}
        assert client.post("media/unavailable", json={"ticket": token, "path": "file"}).status_code == 400
    assert rig.app.media.status(ROOM)["ready"] == 1


def test_lease_expires_during_validation(photos, monkeypatch):
    from wechat_agent.v3.media import library as media
    rig = photos
    original = media.inspect_bytes

    def slow(*args, **kwargs):
        result = original(*args, **kwargs)
        rig.now[0] += FRESH_MS
        return result

    monkeypatch.setattr(media, "inspect_bytes", slow)
    with running_gateway(rig.app) as client:
        token = client.post("events", json=asdict(incoming(rig))).json()["media"][0]["ticket"]
        assert upload(client, token, picture()).status_code == 409
    assert rig.app.media.status(ROOM)["pending"] == 1
    assert not list(rig.app.store.root.glob("v3-media-*"))


def test_device_recovers_accepted_file_when_upload_reply_lost(photos, tmp_path):
    rig = photos
    root = tmp_path / "device"
    exported = []

    def export(key, paths):
        exported.append((key, paths))
        return {"1": picture()}

    with running_gateway(rig.app) as client:
        real = client.post

        def lose(path, **options):
            response = real(path, **options)
            if path == "media":
                response.raise_for_status()
                raise httpx.ReadTimeout("lost")
            return response

        client.post = lose
        with Device(root, client, ROOM, "desk") as device:
            device.stage(incoming(rig))
            assert device.upload() == 1
            with pytest.raises(httpx.ReadTimeout):
                device.upload_media(export)
        client.post = real
        with Device(root, client, ROOM, "desk") as device:
            device.upload_media(export)
            assert not device.media_pending()
    assert exported == [("photo", ("1",))]
    assert rig.app.media.status(ROOM)["ready"] == 1


def test_media_attempts_capped_across_reopens_and_no_request_after_revocation(photos, tmp_path):
    rig = photos
    root = tmp_path / "device"
    exported = []
    with running_gateway(rig.app) as client:
        with Device(root, client, ROOM, "desk") as device:
            device.stage(incoming(rig))
            device.stage(incoming(rig, "retired"))
            assert device.upload() == 2
        rig.app.exclude(ROOM, "retired")
        for _ in range(8):
            with Device(root, client, ROOM, "desk") as device:
                device.upload_media(lambda key, paths: exported.append(key))
                remaining = device.media_pending()
    assert exported == ["photo"]*3 and not remaining
    stats = rig.app.media.status(ROOM)
    assert stats["missing"] == 1 and not stats["pending"]


def test_device_missing_part_is_final_not_a_shift_in_ordinals(photos, tmp_path):
    rig = photos
    with running_gateway(rig.app) as client, Device(tmp_path/"d", client, ROOM, "desk") as device:
        device.stage(Message("record", ALICE, "[转发聊天记录]", rig.now[0], kind="card", images=["2.3", "2.5"]))
        assert device.upload() == 1
        device.upload_media(lambda key, paths: {paths[1]: picture()})
        assert not device.media_pending()
        with rig.app.store.read() as db:
            assert [tuple(r) for r in db.execute("SELECT part,state FROM media ORDER BY ordinal")] == [
                ("2.3", "unavailable"), ("2.5", "ready")]


def test_disabled_never_stages_an_export(rig, tmp_path):
    with running_gateway(rig.app) as client, Device(tmp_path/"d", client, ROOM, "desk") as device:
        device.stage(incoming(rig))
        assert device.upload() == 1
        assert not device.media_pending()
        device.upload_media(lambda *_: pytest.fail("unexpected export"))


def test_late_bare_mention_reissues_only_the_original_authorized_position(photos, tmp_path):
    rig = photos
    with running_gateway(rig.app) as client, Device(tmp_path / "d", client, ROOM, "desk") as device:
        device.stage(incoming(rig))
        assert device.upload() == 1
        old = rig.app.media.tickets(ROOM, "photo")[0]["ticket"]
        device.upload_media(lambda *_: {})
        assert not device.media_pending()
    rig.now[0] += 168_000
    with running_gateway(rig.app) as client, Device(tmp_path / "d", client, ROOM, "desk") as device:
        message = Message("ping", ALICE, "", rig.now[0], True)
        device.stage(message)
        assert device.upload() == 1 and device.media_pending() == 1
        ticket = rig.app.media.tickets(ROOM, "photo")[0]["ticket"]
        assert old != ticket and upload(client, old, picture()).status_code == 400
        seen = []
        def export(key, parts):
            seen.append((key, parts))
            return {"1": picture()}
        device.upload_media(export)
        device.stage(message)
        assert device.upload() == 1 and not device.media_pending()
        assert seen == [("photo", ("1",))]
        assert rig.app.media.status(ROOM)["ready"] == 1
