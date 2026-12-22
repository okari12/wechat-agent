"""Real FFmpeg using generated ramps only. No WeChat or internet."""
import shutil
import subprocess
import time
from dataclasses import replace
from io import BytesIO

import pytest

from wechat_agent.v3.contracts import Rejected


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
    from PIL import Image

    from wechat_agent.v3.media import video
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
    from wechat_agent.v3.media import video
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
