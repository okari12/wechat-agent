"""A run-local video observation, independent of the Windows transport and event format."""
from __future__ import annotations

import time
from base64 import b64encode
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore

from ..context.excerpts import clean
from ..contracts import Rejected
from ..persistence.runtime import check_lease, read_deadline, renew_step
from ..persistence.storage import capabilities
from ..policy.egress import redact
from . import audio, video, voice

_SLOT = BoundedSemaphore(1)


@dataclass(frozen=True)
class Observation:
    """Ordered JPEGs and/or a native video provider's observations, never instructions."""
    frames: tuple[bytes, ...] = ()
    description: str = ""
    wav: bytes = b""


def analyze_video(path, *, info, end, audio_seconds):
    from PIL import Image

    width, height = 512, 480
    sheet = video.frames(path, info, end, grid=2, width=width, height=height)
    frames = []
    with Image.open(BytesIO(sheet)) as image:
        for top in (0, height):
            for left in (0, width):
                out = BytesIO()
                image.crop((left, top, left + width, top + height)).convert("RGB").save(out, "JPEG", quality=88)
                frames.append(out.getvalue())
    wav = b""
    if info.has_audio and audio_seconds:
        try:
            wav = video.audio_track(path, end, audio_seconds)
        except (OSError, TimeoutError, Rejected):
            pass  # A missing or unsupported audio stream never invalidates usable frames.
    return Observation(tuple(frames), wav=wav)


def _transcribe(turn, run, wav, seconds):
    key = run["s"], run["id"]
    with turn.store.write() as db:
        now = turn.clock()
        renew_step(db, run, now)
        if read_deadline(run) - now < 40_000:
            return ""
        try:
            voice.reserve(db, run, "asr", now)
        except Rejected:
            return ""
    try:
        text = redact(clean(turn.speech.transcribe(audio.normalize(wav, seconds)), 2000))
    except Exception:  # noqa: BLE001 - don't expose provider errors or discard the pictures.
        text = ""
    with turn.store.write() as db:
        now = turn.clock()
        voice.complete(db, run, "asr", "finished" if text else "failed", now)
        check_lease(db, run, now)
        db.execute("UPDATE clip_inputs SET transcript=? WHERE s=? AND run=?", (text, *key))
    return text


def _decode(turn, run, row):
    s = run["s"]
    with turn.store.read() as db:
        check_lease(db, run, turn.clock())
        cfg = video.settings(db, s)
        source = db.execute("SELECT content,sha,transcript FROM clip_inputs WHERE s=? AND run=? AND ticket=?",
                            (s, run["id"], row["ticket"])).fetchone()
        speech = (voice.enabled(db, s, "input") and voice.available(turn.speech, "input") and
                  (run["actor"] == row["actor"] or "voice.transcribe" in capabilities(db, s, run["actor"])))
        seconds = voice.settings(db, s)["max_duration"] if speech else 0
    if not source or not source["content"] or sha256(source["content"]).hexdigest() != source["sha"]:
        raise Rejected("media_unavailable")
    left = (read_deadline(run) - turn.clock()) / 1000 - 5
    end = time.monotonic() + min(20, cfg.analysis_timeout_s or 20, left)
    with TemporaryDirectory(prefix="v3-clip-") as folder:
        path = Path(folder) / "input.mp4"
        path.write_bytes(source["content"])
        info = video.probe(path, end)
        video.check_duration(info, cfg.analysis_s)
        video.check_duration(info, cfg.duration_s)
        result = (turn.video_analyzer or analyze_video)(
            path, info=info, end=end, audio_seconds=seconds if source["transcript"] is None else 0,
        )
    return info, result, seconds, source["transcript"]


def _observe(turn, run, row, data):
    if not _SLOT.acquire(timeout=1):
        data["state"] = "video_busy"
        return []
    try:
        info, result, seconds, text = _decode(turn, run, row)
    finally:
        _SLOT.release()
    if (not (result.frames or result.description) or len(result.frames) > 6
            or sum(map(len, result.frames)) > 3 * video.MiB):
        raise Rejected("video_invalid")
    data.update(duration_s=round(info.duration, 2), frame_count=len(result.frames), has_audio=info.has_audio)
    if result.description:
        data["observation"] = clean(result.description, 2000)
    if seconds and info.has_audio:
        if text is None and result.wav:
            text = _transcribe(turn, run, result.wav, seconds)
        if text:
            data.update(transcript=text, audio_until_s=min(seconds, data["duration_s"]))
        else:
            data["transcript_unavailable"] = True
    return [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64encode(image).decode()}}
            for image in result.frames]


def project(turn, run, row, data):
    if row["state"] != "ready":
        return []
    try:
        return _observe(turn, run, row, data)
    except Rejected as exc:
        if str(exc) in {"lease_lost", "access_changed"}:
            raise
        data["state"] = str(exc) if str(exc) in {"video_duration", "video_tools"} else "video_invalid"
    except TimeoutError:
        data["state"] = "video_timeout"
    except (OSError, ValueError, ImportError):
        data["state"] = "video_unavailable"
    return []
