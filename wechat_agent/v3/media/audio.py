"""One wire format. Strip all optional WAV chunks before any external call or playback."""
from __future__ import annotations

import struct
import wave
from io import BytesIO

from ..contracts import Rejected

RATE = 24_000
MAX_SECONDS = 30
MAX_WAV = RATE * 2 * MAX_SECONDS + 4096


def normalize(data, seconds=MAX_SECONDS):
    if (not isinstance(data, bytes) or not 44 <= len(data) <= MAX_WAV or data[:4] != b"RIFF"
            or data[8:12] != b"WAVE" or int.from_bytes(data[4:8], "little") + 8 != len(data)):
        raise Rejected("invalid_audio")
    try:
        with wave.open(BytesIO(data), "rb") as inp:
            frames = inp.getnframes()
            if (inp.getnchannels() != 1 or inp.getsampwidth() != 2 or inp.getframerate() != RATE
                    or inp.getcomptype() != "NONE" or not 0 < frames <= seconds * RATE):
                raise Rejected("invalid_audio")
            pcm = inp.readframes(frames)
            if len(pcm) != frames * 2:
                raise Rejected("invalid_audio")
    except (wave.Error, EOFError, struct.error, OSError, RuntimeError, OverflowError):
        raise Rejected("invalid_audio") from None
    out = BytesIO()
    with wave.open(out, "wb") as dst:
        dst.setparams((1, 2, RATE, 0, "NONE", ""))
        dst.writeframes(pcm)
    return out.getvalue()
