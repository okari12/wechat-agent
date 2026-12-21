"""Authenticated inbound clips, capability negotiation and native uncertainty."""
from base64 import b64encode
from hashlib import sha256

import httpx
import pytest

from wechat_agent.v3.contracts import Message, Rejected
from wechat_agent.v3.delivery.device import Confirmation, Device, _payload
from wechat_agent.v3.delivery.devices import FRESH_MS
from wechat_agent.v3.media import audio as pcm

from .http_support import running_gateway
from .support import ALICE, ROOM, bind
from .test_speech import SAY, record, wav
from .test_speech import audio as audio  # noqa: PLC0414 - shared pytest fixture


def upload(http, ticket, data, **headers):
    return http.post("voice", content=data, headers={
        "Content-Type": "application/octet-stream", "X-V3-Ticket": ticket,
        "X-V3-SHA256": sha256(data).hexdigest(), **headers,
    })


def test_validate_voice_upload_and_recheck_lease_after_decode(audio, monkeypatch):
    rig = audio
    with running_gateway(rig.app) as http:
        record(rig, direct=True)
        row, = http.post("voice/pending", json={}).json()["voice"]
        assert set(row) == {"event", "actor", "ticket"} and row["actor"] == ALICE
        ticket = row["ticket"]
        clip = wav()
        assert upload(http, ticket, clip, **{"X-V3-Lease": "other"}).status_code == 409
        assert upload(http, ticket, clip, **{"X-V3-SHA256": "1"*64}).status_code == 400
        assert upload(http, ticket, b"x"*(pcm.MAX_WAV+1)).status_code == 413
        assert upload(http, ticket, b"x").status_code == 400
        assert http.post("voice/pending", json={"actor": ALICE}).is_error
        original = pcm.normalize

        def delay(*args):
            result = original(*args)
            rig.now[0] += FRESH_MS
            return result

        monkeypatch.setattr(pcm, "normalize", delay)
        assert upload(http, ticket, clip).status_code == 409
        with rig.app.store.read() as db:
            assert db.execute("SELECT state FROM voice_sources").fetchone()[0] == "pending"


def login(device):
    device.heartbeat(read="ok", desktop="ready", rejected=0)


def test_direct_voice_roundtrip_with_live_gateway_and_no_duplicate_submit(audio, tmp_path):
    rig, clips = audio, []
    with running_gateway(rig.app, register=False) as client, Device(tmp_path, client, ROOM, "desk") as d:
        login(d)
        d.stage(Message("native", ALICE, "[语音]", rig.now[0], True, kind="voice"))
        assert d.upload() == 1
        assert rig.app.work_one()
        d.upload_voice(lambda key, actor: clips.append((key, actor)) or wav())
        d.upload_voice(lambda *_: pytest.fail("repeated export"))
        assert clips == [("native", ALICE)]
        rig.model.replies = ["今天适合读书"]
        assert rig.app.work_one()
        sent = []
        assert d.poll(lambda: True, sent.append, formats=("voice",)) == "uncertain"
        assert sent[0].wav == wav() and not sent[0].png and not sent[0].text
        assert not d.poll(lambda: True, sent.append) and len(sent) == 1
        assert not d.db.execute("SELECT 1 FROM voice_exports").fetchone()


def test_voice_device_missing_bytes_bounded_across_restart_and_no_spinning(audio, tmp_path):
    rig, calls = audio, []
    with running_gateway(rig.app, register=False) as client:
        record(rig, direct=True)
        for _ in range(5):
            with Device(tmp_path, client, ROOM, "desk") as d:
                if not calls:
                    login(d)
                    lease = d.lease
                d.lease = lease
                d.upload_voice(lambda *a: calls.append(a))
        assert len(calls) == 3 and not rig.app.voice.pending(ROOM)
        rig.app.work_one()
        assert not rig.speech.asr
        assert rig.app.delivery.claim(ROOM, "desk").kind == "text"


def test_voice_lost_upload_response_does_not_reexport(audio, tmp_path, monkeypatch):
    rig, calls = audio, []
    with running_gateway(rig.app, register=False) as client, Device(tmp_path, client, ROOM, "desk") as d:
        record(rig, direct=True)
        login(d)
        post = client.post

        def lose(path, **kwargs):
            result = post(path, **kwargs)
            if path == "voice":
                raise httpx.ReadError("response lost")
            return result

        monkeypatch.setattr(client, "post", lose)
        with pytest.raises(httpx.ReadError):
            d.upload_voice(lambda *a: calls.append(a) or wav())
        d.upload_voice(lambda *_: pytest.fail("repeated export"))
        assert len(calls) == 1 and not d.db.execute("SELECT 1 FROM voice_exports").fetchone()


@pytest.mark.parametrize("mode", ["no_driver", "corrupt", "supported"])
def test_voice_only_downgraded_before_begin(audio, tmp_path, mode):
    rig, sent = audio, []
    with running_gateway(rig.app, register=False) as client, Device(tmp_path, client, ROOM, "desk") as d:
        login(d)
        bind(rig.app, ROOM, ALICE, "hi", SAY)
        rig.model.replies = ["周末好。"]
        rig.app.receive(ROOM, Message("hi", ALICE, "用语音问好", rig.now[0], True))
        assert rig.app.work_one()
        if mode == "corrupt":
            next(rig.app.store.root.glob("v3-voice-*.wav")).write_bytes(b"corrupt")
        assert client.post("outbox/claim", json={"ready": True, "formats": ["bad"]}, headers=d.headers()).is_error
        formats = ("voice",) if mode != "no_driver" else ()
        assert d.poll(lambda: True, lambda p: sent.append(p) or Confirmation("mymsg"), formats=formats) == "confirmed"
        row, = sent
        if mode == "supported":
            assert row.wav == wav() and not row.text
        else:
            assert "周末好" in row.text and "语音" in row.text and not row.wav
        assert not d.poll(lambda: True, sent.append)


@pytest.mark.parametrize("data", [b"invalid", wav(seconds=31), wav(rate=16000)])
def test_native_packet_rejects_invalid_audio_even_with_checksum(data):
    with pytest.raises(Rejected):
        _payload(
            ROOM,
            {"item": "packet", "kind": "voice", "wav": b64encode(data), "sha256": sha256(data).hexdigest()},
        )
