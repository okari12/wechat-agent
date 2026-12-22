"""Synthetic desktop and local HTTP only. No native application is opened."""

from base64 import b64encode
from hashlib import sha256

import pytest

from adapters.windows_wechat.v3.desktop import Desktop
from evals.v3.desktop_fixture import ROOM as DESKTOP
from evals.v3.desktop_fixture import Chat, Window
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.delivery.device import Device, Payload, _payload

from .http_support import running_gateway
from .native_support import run
from .support import ALICE, ROOM, deliver
from .test_read_assets import MEDIA, approved, load
from .test_read_assets import gallery as gallery  # noqa: PLC0414 - shared pytest fixture
from .test_video_transport import DATA
from .test_video_transport import queued as queued  # noqa: PLC0414 - shared pytest fixture


def test_matching_checksum_does_not_make_a_non_image_an_original():
    data = b"not a picture"
    part = {"kind": "image", "image": b64encode(data).decode(), "sha256": sha256(data).hexdigest()}
    with pytest.raises(Rejected):
        _payload(ROOM, {"item": "one", "kind": "image", "originals": [part]})


@pytest.mark.parametrize("change", ["contents", "target", "account"])
def test_recheck_file_and_destination_after_desktop_gate(tmp_path, change):
    chat = Chat()
    window = Window(chat)
    path = tmp_path / "clip.mp4"
    path.write_bytes(DATA)
    sent = []
    window.send_file = lambda *args, **kwargs: sent.append(args)

    def gate():
        if change == "contents":
            path.write_bytes(DATA[:-1] + b"!")
        elif change == "target":
            window.name = "另一群"
        else:
            chat.account = "other"

    desktop = Desktop(chat, window, DESKTOP, chat.name, active=lambda _: True, gate=gate, timeout=0)
    desktop.video_enabled = True
    assert not desktop.submit(Payload(DESKTOP, "item", "", b"", video=path))
    assert not sent


def queue_gallery(r):
    load(r, 3)
    r.model.replies.extend([approved(r, (1, 2, 0), layout="bundle"), "附件"])
    rid = run(r, MEDIA)
    deliver(r)
    r.app.verified_original_devices = {(ROOM.key, "desk", "forward_bundle")}
    return rid


@pytest.mark.parametrize("change", ["order", "count", "item", "kind", "disabled"])
def test_originals_match_manifest_before_permit(gallery, tmp_path, change):
    r = gallery
    rid = queue_gallery(r)
    sent = []
    with (
        running_gateway(r.app, register=False) as http,
        Device(tmp_path / "desk", http, ROOM, "desk") as adapter,
    ):
        adapter.heartbeat(read="ok", desktop="ready", rejected=0)
        post = adapter.post

        def alter(path, request):
            response = post(path, request)
            if path == "outbox/claim":
                packet = response["packet"]
                if change == "order":
                    packet["originals"].reverse()
                elif change == "count":
                    packet["originals"].pop()
                elif change == "item":
                    packet["item"] = "another"
                elif change == "kind":
                    packet["kind"] = "image"
                    packet["originals"] = packet["originals"][:1]
                else:
                    r.app.verified_original_devices = set()
            return response

        adapter.post = alter
        adapter.poll(lambda: True, sent.append, formats=("forward_bundle", "original_image"))
    assert not sent
    with r.app.store.read() as db:
        assert (
            db.execute(
                "SELECT begun FROM attempts a JOIN outbox o ON a.item=o.id WHERE o.run=? AND o.part=1", (rid,)
            ).fetchone()[0]
            is None
        )


@pytest.mark.parametrize("missing", [False, True])
def test_fallback_reason_distinguishes_missing_file_from_unsupported_device(queued, missing):
    r = queued
    if missing:
        (r.app.store.root / r.asset).unlink()
    with running_gateway(r.app) as http:
        packet = http.post(
            "outbox/claim", json={"ready": True, "formats": ["video"] if missing else []}
        ).json()["packet"]
        assert packet["kind"] == "text"
    codes = [e["code"] for e in r.app.status(ROOM, ALICE, r.rid)["trace"]]
    assert "video_fallback" in codes
    assert ("asset_unavailable" if missing else "format_unsupported") in codes


def test_late_ordered_confirmation_settles_once_without_resubmitting(gallery):
    r = gallery
    rid = queue_gallery(r)
    delivery = r.app.delivery
    packet = delivery.claim(ROOM, "desk")
    assert delivery.begin(ROOM, "desk", packet.attempt)
    ordered = [checksum for _, checksum in packet.parts]
    r.now[0] += 61000
    assert not delivery.claim(ROOM, "desk")
    assert delivery.receipt(ROOM, "desk", packet.attempt, "confirmed", digests=ordered[::-1]) == "uncertain"
    for evidence in (ordered, ordered, ordered[::-1]):
        assert delivery.receipt(ROOM, "desk", packet.attempt, "confirmed", digests=evidence) == "confirmed"
    assert not delivery.claim(ROOM, "desk")
    codes = [e["code"] for e in r.app.status(ROOM, ALICE, rid)["trace"]]
    assert codes.count("confirmed") == 2  # Caption and the entire bundle.


def test_legacy_original_device_gets_explained_text_in_same_attempt(gallery):
    rid = queue_gallery(gallery)
    with running_gateway(gallery.app) as http:
        packet = http.post("outbox/claim", json={"ready": True, "formats": ["forward_bundle"]}).json()[
            "packet"
        ]
        assert packet["kind"] == "text" and "核验" in packet["text"] and "originals" not in packet
        body = {"attempt": packet["attempt"]}
        assert http.post("outbox/begin", json=body).json()["permit"]
        assert http.post("outbox/receipt", json=dict(body, result="confirmed")).json()["state"] == "confirmed"
    info = gallery.app.status(ROOM, ALICE, rid)
    assert info["outcome"] == "partial" and any(e["code"] == "proof_unsupported" for e in info["trace"])


def test_png_signature_and_checksum_alone_do_not_prove_a_valid_image():
    raw = b"\x89PNG\r\n\x1a\nnot a PNG"
    packet = {
        "kind": "image",
        "item": "photo",
        "image": b64encode(raw).decode(),
        "sha256": sha256(raw).hexdigest(),
    }
    with pytest.raises(Rejected):
        _payload(ROOM, packet)
