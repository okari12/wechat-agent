"""Real FFmpeg using generated ramps only. No WeChat or internet."""
import json
import shutil
import subprocess
import time
from base64 import b64decode
from contextlib import closing, nullcontext
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from unittest.mock import Mock

import pytest
from PIL import Image

from adapters.windows_wechat.v3 import clips, native
from adapters.windows_wechat.v3.inbound import Inbox
from adapters.windows_wechat.v3.media_worker import MediaPump
from evals.v3.desktop_fixture import DM, ROOM, Chat, row
from wechat_agent.v3.contracts import Message, Rejected
from wechat_agent.v3.delivery.device import Device
from wechat_agent.v3.media import audio, video
from wechat_agent.v3.media.clip_analysis import Observation

from .http_support import running_gateway


@pytest.fixture(scope="module")
def movies(tmp_path_factory):
    if not all(shutil.which(cmd) for cmd in ("ffmpeg", "ffprobe")):
        pytest.skip("FFmpeg and ffprobe integration")
    folder = tmp_path_factory.mktemp("movies")
    files = []
    for i, (size, codec) in enumerate([("320x180", "libx264"), ("300x450", "mpeg4")]):
        output = folder / f"synthetic{i}.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc2=s={size}:r=12:d=2",
                        "-f", "lavfi", "-i", "anullsrc=channel_layout=mono:sample_rate=24000", "-shortest",
                        "-metadata", "comment=synthetic-private-tag", "-c:v", codec, "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-t", "2", str(output)], check=True, timeout=10)
        files.append(output)
    return files


@pytest.mark.parametrize("i", [0, 1])
def test_real_frames_and_safe_output_compatible_or_transcoded(movies, i, tmp_path):
    source, original = movies[i], movies[i].read_bytes()
    assert b"synthetic-private-tag" in original
    end = time.monotonic() + 15
    info = video.probe(source, end)
    assert 1.95 <= info.duration <= 2.15
    sheet = video.frames(source, info, end)
    with Image.open(BytesIO(sheet)) as image:
        assert image.size == (960, 720)
        for x, y in [(5, 5), (325, 245), (645, 485)]:
            assert len(image.crop((x, y, x+307, y+228)).getcolors(maxcolors=100000)) > 100
    path, method = video.fit(source, tmp_path, info, video.Limits(enabled=True), end)
    assert method == ("remux" if i == 0 else "transcode")
    result = video.probe(path, end)
    assert result.compatible and abs(result.duration-info.duration) < .25
    assert result.width % 2 == result.height % 2 == 0
    assert b"synthetic-private-tag" not in path.read_bytes()
    assert source.read_bytes() == original


def test_forbidden_inputs_never_opened_and_no_partial_video(movies, tmp_path, monkeypatch):
    fake = tmp_path/"broken.mp4"
    fake.write_bytes(b"#EXTM3U\nhttps://example.org/video")
    with pytest.raises(Rejected, match="video_invalid"):
        video.probe(fake, time.monotonic()+2)
    info = video.probe(movies[0], time.monotonic()+5)
    with pytest.raises(TimeoutError):
        video.frames(movies[0], info, time.monotonic()-1)
    for analysis, limits in [(False, video.Limits(duration_s=1)), (True, video.Limits(analysis_s=1))]:
        with pytest.raises(Rejected, match="video_duration"):
            video.check_duration(info, limits.seconds(analysis))
    dest = tmp_path/"incomplete"
    dest.mkdir()
    monkeypatch.setattr(video, "probe", lambda *a: replace(info, duration=0.2))
    with pytest.raises(Rejected, match="video_invalid"):
        video.fit(movies[0], dest, info, video.Limits(enabled=True), time.monotonic()+5)
    assert not list(dest.iterdir())


def test_native_quote_to_frames_and_audio(trial, tmp_path, movies, monkeypatch):
    app, chat, spoken = trial.app, Chat(), []
    app.configure(ROOM, enabled=True)
    app.set_media(ROOM, enabled=True)
    app.set_voice(ROOM, input_enabled=True, output_enabled=False, max_duration=1)
    chat.transcribe = lambda wav: spoken.append(audio.normalize(wav, 1)) or "开幕了"
    app.speech, chat.account_dir = chat, tmp_path
    at = trial.now[0] // 1000
    month = time.strftime("%Y-%m", time.gmtime(at + 8*3600))
    target = tmp_path / "msg" / "video" / month / ("a"*32 + ".mp4")
    target.parent.mkdir(parents=True)
    shutil.copyfile(movies[1], target)
    original = row("[视频]", type="视频", create_time=at, server_id=None)
    quote = row("[引用]", type="文件/链接/卡片", local_id=101, sort_seq=1235, create_time=at, server_id=None)
    xml = "<appmsg><type>57</type><title>评价一下</title><refermsg><svrid>890</svrid></refermsg></appmsg>"
    full = {100: dict(original, local_type=43, server_id="890", packed_info=b"\x0a\x20" + b"a"*32),
            101: dict(quote, server_id="891", content=xml)}
    chat.get_message_row = lambda peer, key, shard: full[key]
    monkeypatch.setattr(native, "_reader", lambda scope: nullcontext(chat))
    with running_gateway(app, scope=ROOM) as http, Device(tmp_path / "wx", http, ROOM, "desk") as device:
        reader = Inbox(device, chat)
        assert reader.scan() == 0
        chat.rows.append(original)
        assert reader.scan() == device.upload() == 1 and not device.media_pending()
        chat.rows.append(quote)
        assert reader.scan() == device.upload() == device.media_pending() == 1
        rid = app.work_one()
        assert rid and not trial.model.calls
        with closing(MediaPump(device, native.export_factory("preview", chat.name))) as pump:
            assert not pump.needs_ui
            pump.advance()
            pump.finish(timeout=5)
        assert not device.media_pending()
    trial.model.replies = ["开幕这几个镜头很有动感。"]
    assert app.work_one() == rid
    text, *images = trial.model.calls[0]["messages"][0]["content"]
    data = json.loads(text["text"])
    assert data["request"] == "评价一下" and str(tmp_path) not in text["text"]
    assert data["video"]["transcript"] == "开幕了" and data["video"]["audio_until_s"] == len(spoken) == 1
    frames = {b64decode(im["image_url"]["url"].split(",")[1]) for im in images}
    assert len(frames) == 4 and all(Image.open(BytesIO(frame)).format == "JPEG" for frame in frames)
    with app.store.read() as db:
        assert not db.execute("SELECT 1 FROM clip_inputs").fetchone()
        assert db.execute("SELECT text FROM outbox WHERE run=?", (rid,)).fetchone()[0] == "开幕这几个镜头很有动感。"


@pytest.mark.parametrize("mode", ["disabled", "asr_error", "timeout", "native", "revoke"])
def test_adjacent_dm_clip(trial, movies, mode):
    app, at, raw = trial.app, trial.now[0], movies[0].read_bytes()
    app.configure(DM, enabled=True)
    app.set_media(DM, enabled=True)
    app.grant(DM, "alice", {"media.read"})
    app.speech = Mock(transcribe=Mock(side_effect=TimeoutError))
    app.set_voice(DM, input_enabled=mode == "asr_error", output_enabled=False)
    if mode == "native":
        app.video_analyzer = lambda path, **kw: Observation(description="蓝色背景")
    app.receive(DM, Message("v", "alice", "[视频]", at, kind="video"))
    rid = app.receive(DM, Message("q", "alice", "评价一下", at, True))
    ticket = app.clips.tickets(DM, "q")[0]["ticket"]
    if mode == "timeout":
        assert app.work_one() == rid and not trial.model.calls
        trial.now[0] += 21_000
    elif mode == "revoke":
        app.exclude(DM, "v")
        with pytest.raises(Rejected, match="invalid_ticket"):
            app.clips.upload(DM, ticket, raw, sha256(raw).hexdigest())
        return
    else:
        app.clips.upload(DM, ticket, raw, sha256(raw).hexdigest())
    trial.model.replies = ["收到"]
    assert app.work_one() == rid
    content = trial.model.calls[0]["messages"][0]["content"]
    assert app.speech.transcribe.call_count == int(mode == "asr_error")
    if mode in ("asr_error", "disabled"):
        assert len(content) == 5
    elif mode == "native":
        assert json.loads(content)["video"]["observation"] == "蓝色背景"
    else:
        assert json.loads(content)["video"]["state"] == "not_downloaded"


def test_no_clip_from_message_path_or_unscoped_reference(trial, tmp_path):
    chat, app, at = Chat(), trial.app, trial.now[0]
    chat.account_dir = tmp_path
    outside = tmp_path / "injected.mp4"
    outside.write_bytes(b"1234ftyp" + bytes(16))
    record = row(str(outside), type="视频", local_type=43, packed_info=bytes(outside))
    assert not clips.local(chat, ROOM, record, record)
    app.configure(ROOM, enabled=True)
    app.set_media(ROOM, enabled=True)
    app.grant(ROOM, "bob", set(), denied={"history.read"})
    app.receive(ROOM, Message("v", "alice", "[视频]", at, kind="video"))
    app.receive(ROOM, Message("q", "bob", "评价一下", at, True, reply_to="v"))
    assert not app.clips.tickets(ROOM, "q")
