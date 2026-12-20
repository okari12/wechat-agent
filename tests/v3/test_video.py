"""Real FFmpeg using generated ramps only. No WeChat or internet."""
from dataclasses import replace
from io import BytesIO
import json
from pathlib import Path
import shutil
import subprocess
import time

import pytest

from wechat_agent.v3.contracts import Rejected
from .support import ALICE, ROOM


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


def test_independent_limits_are_scoped_dynamic_and_do_not_mutate_defaults(rig):
    from wechat_agent.v3.video import Limits, MiB
    from wechat_agent.v3.sites import configured
    from .test_shares import OTHER
    rig.app.configure(OTHER, enabled=True)
    assert not rig.app.video_settings(ROOM)["enabled"]
    rig.app.set_video(ROOM, enabled=True, download_mb=160, send_mb=56, duration_s=900, site_duration_s={"bilibili": 320},
                      analysis_mb=13, analysis_s=80, analysis_timeout_s=15)
    cfg = Limits(**rig.reopen().video_settings(ROOM))
    assert cfg.source_limit(False) == 160*MiB and cfg.source_limit(True) == 13*MiB
    sites = configured(("bilibili",))
    profile = sites.duration("https://www.bilibili.com/video/demo")
    assert cfg.seconds(False, profile) == 320
    assert cfg.seconds(False, sites.duration("https://bilibili.com.example/demo")) == 900
    assert cfg.seconds(False, configured(()).duration("https://www.bilibili.com/video/demo")) == 900
    assert cfg.seconds(True, sites.duration("https://player.bilibili.com/demo")) == 80
    assert Limits().seconds(False, profile) == 300
    assert Limits(site_duration_s={"bilibili": 0}).seconds(False, profile) == 480
    assert Limits(**rig.app.video_settings(OTHER)) == Limits()
    assert not rig.app.video_settings(OTHER)["enabled"]
    with rig.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM grants WHERE capability='links.media'").fetchone()


@pytest.mark.parametrize("bad", [dict(enabled=1), dict(duration_s=True), dict(download_mb=201),
                               dict(site_duration_s={"example": 1801}), dict(site_duration_s={"": 30}),
                               dict(site_duration_s=0), dict(site_duration_s={"example": False}),
                               dict(duration_s=3601), dict(target_mb=51, send_mb=50), dict(send_mb=0),
                               dict(analysis_timeout_s=-1), dict(max_images=5), dict(search_candidates=6),
                               dict(search_candidates=True), dict(unknown=0)])
def test_invalid_limits_fail_as_a_single_change(rig, bad):
    with pytest.raises(Rejected):
        rig.app.set_video(ROOM, **bad)
    assert not rig.app.video_settings(ROOM)["enabled"]


@pytest.mark.parametrize("i", [0, 1])
def test_real_frames_and_safe_output_compatible_or_transcoded(movies, i, tmp_path):
    from PIL import Image
    from wechat_agent.v3 import video
    source = movies[i]
    original = source.read_bytes()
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
    from wechat_agent.v3 import video
    fake = tmp_path/"broken.mp4"
    fake.write_bytes(b"#EXTM3U\nhttps://example.org/video")
    with pytest.raises(Rejected, match="video_invalid"):
        video.probe(fake, time.monotonic()+2)
    info = video.probe(movies[0], time.monotonic()+5)
    with pytest.raises(TimeoutError):
        video.frames(movies[0], info, time.monotonic()-1)
    with pytest.raises(Rejected, match="video_duration"):
        video.check_duration(info, video.Limits(duration_s=1).seconds(False))
    with pytest.raises(Rejected, match="video_duration"):
        video.check_duration(info, video.Limits(analysis_s=1).seconds(True))
    dest = tmp_path/"incomplete"
    dest.mkdir()
    monkeypatch.setattr(video, "probe", lambda *a: replace(info, duration=0.2))
    with pytest.raises(Rejected, match="video_invalid"):
        video.fit(movies[0], dest, info, video.Limits(enabled=True), time.monotonic()+5)
    assert not list(dest.iterdir())


def test_zero_target_does_not_override_send_limit(movies, tmp_path):
    from wechat_agent.v3 import video
    end = time.monotonic()+5
    source = tmp_path/"padded.mp4"
    source.write_bytes(movies[0].read_bytes()+bytes(video.MiB))
    info = video.probe(source, end)
    with pytest.raises(Rejected, match="video_size"):
        video.fit(source, tmp_path, info, video.Limits(send_mb=1, target_mb=0), end)
