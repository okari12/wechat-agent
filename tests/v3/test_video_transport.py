"""A native delivery uses verified chunks bound to an unsubmitted attempt, never a caller path."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest

from adapters.windows_wechat.v3.desktop import Desktop
from evals.v3.desktop_fixture import ROOM as DESKTOP
from evals.v3.desktop_fixture import Chat, Window, row
from wechat_agent.v3.delivery.device import Confirmation, Device, Payload
from wechat_agent.v3.delivery.outbox import enqueue
from wechat_agent.v3.media import video
from wechat_agent.v3.workspace import assets

from .http_support import running_gateway
from .support import ALICE, MONTH, ROOM, ask, deliver

DATA = b"\x00\x00\x00\x18ftypisom"+b"x"*(2*1024**2+31)


@pytest.fixture
def queued(rig):
    rig.rid = ask(rig, "ask", "每月四号提醒发月报", MONTH)
    assert deliver(rig).kind == "text"
    with TemporaryDirectory(dir=rig.app.store.root) as folder:
        source = Path(folder)/"new.mp4"
        source.write_bytes(DATA)
        rig.asset = assets.publish_video(rig.app.store.root, source)
    with rig.app.store.write() as db:
        enqueue(db, ROOM.key, rig.rid, rig.now[0], "设备没能发送视频。", rig.asset, part=1, kind="video")
    return rig


def test_no_video_path_or_inline_binary_in_control_channel_and_reject_after_begin(queued):
    r = queued
    with running_gateway(r.app) as http:
        claim = http.post("outbox/claim", json={"ready": True, "formats": ["voice","video"]})
        assert claim.is_success and len(claim.content) < 2048 and r.asset not in claim.text
        packet = claim.json()["packet"]
        attempt = packet["attempt"]
        assert packet["size"] == len(DATA) and packet["sha256"] == sha256(DATA).hexdigest()
        fetch = lambda **k: http.post("outbox/chunk", json={"attempt": attempt, "offset": 0, **k})
        for invalid in [{"offset": -1}, {"offset": 1}, {"offset": True}, {"offset": len(DATA)},
                        {"path": r.asset}, {"attempt": "bad"}]:
            assert fetch(**invalid).is_error
        first = fetch()
        assert first.headers["content-type"] == "application/octet-stream"
        assert first.content == DATA[:video.CHUNK]
        assert fetch(offset=video.CHUNK).content == DATA[video.CHUNK:]
        assert http.post("outbox/begin", json={"attempt": attempt}).json()["permit"]
        assert fetch().is_error


def test_chunk_authority_revoked_mid_read(queued):
    r = queued
    with running_gateway(r.app) as http:
        packet = http.post("outbox/claim", json={"ready": True,"formats":["video"]}).json()["packet"]
        r.app.grant(ROOM, ALICE, set())
        assert http.post("outbox/chunk", json={"attempt": packet["attempt"], "offset": 0}).is_error
        assert not http.post("outbox/begin", json={"attempt": packet["attempt"]}).json()["permit"]


@pytest.mark.parametrize("mode", ["confirmed", "unknown", "tamper", "offline", "unsupported", "missing"])
def test_only_pass_verified_private_video_once_before_deleting_it(queued, tmp_path, mode, monkeypatch):
    r, sent = queued, []
    root = tmp_path / "device"
    if mode == "missing":
        (r.app.store.root/r.asset).unlink()

    def submit(p):
        sent.append(p)
        if p.video:
            assert p.video.read_bytes() == DATA and not p.text and not p.png and not p.wav
        return Confirmation("native-video") if mode != "unknown" else None

    def intercept(response):
        if response.request.url.path.endswith("/outbox/chunk"):
            if mode == "tamper":
                response.read()
                response._content = b"!" + response.content[1:]
            if mode == "offline":
                raise httpx.ReadTimeout("interrupted")

    with running_gateway(r.app, register=False) as http, Device(root, http, ROOM, "desk") as d:
        http.event_hooks["response"] = [intercept]
        d.heartbeat(read="ok", desktop="ready", rejected=0)
        formats = () if mode == "unsupported" else ("video",)
        result = d.poll(lambda: True, submit, formats=formats)
        if mode == "offline":
            assert result == "pending" and not sent
            r.now[0] += 1000
            http.event_hooks["response"] = []
            assert d.poll(lambda: True, submit, formats=formats) == "confirmed"
        elif mode == "tamper":
            assert result == "failed" and not sent
        elif mode in ("missing", "unsupported"):
            assert result == "confirmed" and "视频" in sent[0].text and not sent[0].video
            assert r.app.status(ROOM, ALICE, r.rid)["outcome"] == "partial"
        else:
            assert result == ("confirmed" if mode == "confirmed" else "uncertain")
            assert len(sent) == 1 and not sent[0].video.exists()
        assert not d.poll(lambda: True, submit, formats=formats) and len(sent) <= 1
        assert not list(root.glob("v3-submit-*"))


@pytest.mark.parametrize("reported", ["视频", "文件/链接/卡片", "文本"])
def test_windows_video_requires_positive_video_evidence(tmp_path, reported):
    chat = Chat()
    window = Window(chat)
    file = tmp_path / "clip.mp4"
    file.write_bytes(DATA)

    def send(path, who, verify):
        assert Path(path) == file and who is None and verify is False
        chat.rows.append(row("", type=reported, sender_username=DESKTOP.account))
        return {"status": "success"}

    window.send_file = send
    desktop = Desktop(chat, window, DESKTOP, chat.name, active=lambda _: True, gate=lambda: None, timeout=0)
    packet = Payload(DESKTOP, "item", "", b"", video=file)
    assert not desktop.submit(packet) and not chat.rows
    desktop.video_enabled = True
    assert bool(desktop.submit(packet)) == (reported == "视频")
    assert len(chat.rows) == 1
