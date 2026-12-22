"""Per-scope transfer policy and bounded local MP4 operations. Never pass a URL to a codec."""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import time
import wave
from dataclasses import asdict, dataclass, field
from fractions import Fraction
from io import BytesIO
from pathlib import Path

from ..contracts import MAX_SHARE_IMAGES, Rejected, encode, identity
from ..persistence.storage import policy
from . import audio

MiB = 1024 * 1024
MAX_SIZE = 200 * MiB
INBOUND_BYTES = 24 * MiB
ADJACENT_MS = 180_000
CHUNK = 2 * MiB
RANGES = {"download_mb": (0, 200), "target_mb": (0, 100), "send_mb": (1, 200),
          "duration_s": (0, 3600), "analysis_mb": (0, 100),
          "analysis_s": (1, 1800), "analysis_timeout_s": (0, 120), "max_images": (0, MAX_SHARE_IMAGES),
          "search_candidates": (0, 5)}


@dataclass(frozen=True)
class Limits:
    enabled: bool = False
    download_mb: int = 100
    target_mb: int = 14
    send_mb: int = 24
    duration_s: int = 480
    site_duration_s: dict[str, int] = field(default_factory=dict)
    analysis_mb: int = 30
    analysis_s: int = 180
    analysis_timeout_s: int = 30
    max_images: int = 3
    search_candidates: int = 0

    def __post_init__(self):
        if type(self.enabled) is not bool or self.target_mb > self.send_mb:
            raise Rejected("invalid_video_settings")
        if (not isinstance(self.site_duration_s, dict) or len(self.site_duration_s) > 32
                or any(not isinstance(k, str) or not re.fullmatch("[a-z][a-z0-9_]{0,31}", k)
                       or type(v) is not int or not 0 <= v <= 1800 for k, v in self.site_duration_s.items())):
            raise Rejected("invalid_video_settings")
        for name, (low, high) in RANGES.items():
            n = getattr(self, name)
            if type(n) is not int or not low <= n <= high:
                raise Rejected("invalid_video_settings")

    def source_limit(self, analysis):
        return (self.analysis_mb if analysis else self.download_mb)*MiB

    def seconds(self, analysis, profile=None):
        if analysis:
            return self.analysis_s
        if profile:
            name, default = profile
            return self.site_duration_s.get(name, default) or self.duration_s
        return self.duration_s


def settings(db, s):
    policy(db, s)
    row = db.execute("SELECT value FROM video_settings WHERE s=?", (s,)).fetchone()
    return Limits(**json.loads(row["value"])) if row else Limits()


def configure(db, s, **changes):
    old = settings(db, s)
    try:
        limits = Limits(**{**asdict(old), **changes})
    except TypeError:
        raise Rejected("invalid_video_settings") from None
    if limits != old:
        db.execute("INSERT OR REPLACE INTO video_settings VALUES(?,?)", (s, encode(asdict(limits))))
        db.execute("DELETE FROM share_cache WHERE s=?", (s,))
        db.execute("UPDATE scopes SET policy=policy+1 WHERE s=?", (s,))
    return asdict(limits)


@dataclass(frozen=True)
class Info:
    duration: float
    width: int
    height: int
    compatible: bool
    has_audio: bool = False


def _run(cmd, end, allowed):
    left = min(allowed, end-time.monotonic())
    if left <= 0:
        raise TimeoutError()
    binary = shutil.which(cmd[0])
    if not binary:
        raise Rejected("video_tools")
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "SYSTEMROOT", "WINDIR", "TMPDIR", "TMP", "TEMP", "LANG"}}
    try:
        proc = subprocess.run([binary, "-v", "error", *cmd[1:]], env=env, timeout=left, check=False,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise TimeoutError() from None
    if proc.returncode or len(proc.stdout) > 3*MiB:
        raise Rejected("video_invalid")
    return proc.stdout


def _input(path):
    if (not isinstance(path, Path) or path.is_symlink() or not path.is_file()
            or not 16 <= path.stat().st_size <= MAX_SIZE):
        raise Rejected("video_invalid")
    with path.open("rb") as f:
        if f.read(12)[4:8] != b"ftyp":
            raise Rejected("video_invalid")
    return ["-protocol_whitelist", "file", "-f", "mov", "-enable_drefs", "0",
            "-max_streams", "8", "-threads", "2", "-i", str(path.resolve())]


def probe(path, end):
    raw = _run(["ffprobe", "-show_entries",
                "format=duration:stream=index,codec_name,width,height,duration,codec_type,pix_fmt,avg_frame_rate",
                "-of", "json", *_input(path)], end, 5)
    try:
        result = json.loads(raw)
        streams = result["streams"]
        main, = [stream for stream in streams if stream["codec_type"] == "video"]
        audio = [stream for stream in streams if stream["codec_type"] == "audio"]
        duration = max(float(result["format"]["duration"]), float(main.get("duration", 0)))
        width, height = int(main["width"]), int(main["height"])
        fps = Fraction(main["avg_frame_rate"])
        if (not math.isfinite(duration) or not 0.1 <= duration <= 3600 or not 0 < fps <= 120
                or not 8 <= min(width, height) <= max(width, height) <= 4096 or width*height > 9_000_000):
            raise ValueError()
        compatible = (main["codec_name"] == "h264" and main["pix_fmt"] == "yuv420p"
                      and (not audio or audio[0]["codec_name"] == "aac")
                      and max(width, height) <= 1920 and fps <= 60 and not (width % 2 or height % 2))
        return Info(duration, width, height, compatible, bool(audio))
    except (KeyError, TypeError, ValueError, OverflowError, ZeroDivisionError):
        raise Rejected("video_invalid") from None


def check_duration(info, seconds):
    if seconds and info.duration > seconds + 0.05:
        raise Rejected("video_duration")


def frames(path, info, end, *, grid=3, width=320, height=240):
    filters = (f"fps=fps={grid * grid / info.duration:.9f}:round=up:start_time=0,"
               f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
               f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,tile={grid}x{grid}")
    raw = _run(["ffmpeg", "-nostdin", *_input(path), "-map", "0:v:0", "-an", "-frames:v", "1",
                "-vf", filters, "-threads", "2", "-c:v", "png", "-f", "image2pipe", "pipe:1"], end, 16)
    if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise Rejected("video_invalid")
    return raw


def audio_track(path, end, seconds):
    """Decode only the authorized prefix as mono PCM. Never reuse container metadata."""
    if not 0 < seconds <= audio.MAX_SECONDS:
        raise Rejected("invalid_audio")
    pcm = _run(["ffmpeg", "-nostdin", *_input(path), "-map", "0:a:0", "-vn", "-t", str(seconds),
                "-ac", "1", "-ar", str(audio.RATE), "-f", "s16le", "pipe:1"], end, 5)
    if not 0 < len(pcm) <= audio.RATE * seconds * 2 or len(pcm) % 2:
        raise Rejected("invalid_audio")
    out = BytesIO()
    with wave.open(out, "wb") as dst:
        dst.setparams((1, 2, audio.RATE, 0, "NONE", ""))
        dst.writeframes(pcm)
    return out.getvalue()


def fit(source, folder, info, cfg, end):
    """Remux when possible. Check actual size, duration and codec after producing a new file."""
    size, hard = source.stat().st_size, cfg.send_mb*MiB
    if size > hard and not cfg.target_mb:
        raise Rejected("video_size")
    transcode = not info.compatible or cfg.target_mb and size > cfg.target_mb*MiB
    args = ["ffmpeg", "-nostdin", "-n", *_input(source), "-map", "0:v:0", "-map", "0:a:0?",
            "-map_metadata", "-1", "-map_chapters", "-1", "-sn", "-dn"]
    if transcode:
        rate = int((cfg.target_mb or cfg.send_mb)*MiB*8*0.90/info.duration)-64_000
        if rate < 96_000:
            raise Rejected("video_size")
        rate = min(3_000_000, rate)
        args += ["-vf", ("scale=w='min(iw,1280)':h='min(ih,1280)':force_original_aspect_ratio=decrease:"
                 "force_divisible_by=2"), "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast",
                 "-maxrate", str(rate), "-bufsize", str(rate), "-b:v", str(rate), "-fpsmax", "30",
                 "-threads", "2", "-c:a", "aac", "-b:a", "64k", "-ac", "2"]
    else:
        args += ["-c", "copy"]
    output = folder / (identity()+".mp4")
    try:
        _run([*args, "-fs", str(hard+65536), "-movflags", "+faststart", "-f", "mp4", str(output)], end, 48)
        if not 0 < output.stat().st_size <= hard:
            raise Rejected("video_size")
        final = probe(output, end)
        if not final.compatible or abs(final.duration-info.duration) > 0.25:
            raise Rejected("video_invalid")
        return output, "transcode" if transcode else "remux"
    except BaseException:
        output.unlink(missing_ok=True)
        raise
