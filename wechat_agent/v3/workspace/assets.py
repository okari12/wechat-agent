"""Private output cache. Never walk the WeChat archive or follow a link."""
from __future__ import annotations

import os
import re
import stat
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from ..contracts import identity
from ..documents.formats import MAX_BYTES, MIME
from ..media import audio, video

MAX_IMAGE = 4 * 1024 * 1024
_NAME = re.compile(r"v3-(?:report|sticker|chart|share)-[0-9a-f]{32}-([0-9a-f]{64})\.png")
_DOCUMENT = re.compile(r"v3-document-[0-9a-f]{32}-([0-9a-f]{64})\.([a-z]{3,4})")
_VIDEO = re.compile(r"v3-video-[0-9a-f]{32}-([0-9a-f]{64})\.mp4")
_VOICE = re.compile(r"v3-voice-[0-9a-f]{32}-([0-9a-f]{64})\.wav")
_ORIGINAL = re.compile(r"v3-original-[0-9a-f]{32}-([0-9a-f]{64})\.(?:jpg|png|webp)")


def render_image(root: Path, payload: bytes, *, sticker=False, chart=False) -> str:
    """Validate before publication, including PNG structure, size and layout bounds."""
    from PIL import Image

    if not payload.startswith(b"\x89PNG\r\n\x1a\n") or len(payload) > MAX_IMAGE:
        raise ValueError("invalid_image")
    try:
        with Image.open(BytesIO(payload), formats=["PNG"]) as image:
            valid = max(image.size) <= 512 if sticker else image.width == 1080 and 1 <= image.height <= 7200
            if not valid:
                raise ValueError("invalid_image")
            image.verify()
    except (SyntaxError, OSError, Image.DecompressionBombError):
        raise ValueError("invalid_image") from None
    kind = "sticker" if sticker else "chart" if chart else "report"
    return _publish(root, kind, "png", payload)


def render_share(root: Path, payload: bytes):
    from ..media.library import inspect_bytes
    if len(payload) > MAX_IMAGE or not payload.startswith(b"\x89PNG"):
        raise ValueError("invalid_image")
    inspect_bytes(payload)
    return _publish(root, "share", "png", payload)


def original(root, payload, mime):
    suffix = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}.get(mime)
    if not suffix or len(payload)>MAX_IMAGE:
        raise ValueError("invalid_image")
    return _publish(root, "original", suffix, payload)


def document(root, payload, mime):
    suffix = next((ext for ext, kind in MIME.items() if kind == mime), "")
    if not suffix or not 0 < len(payload) <= MAX_BYTES:
        raise ValueError("invalid_media")
    return _publish(root, "document", suffix, payload)


def load_document(root, name):
    match = _DOCUMENT.fullmatch(name)
    if not match or match[2] not in MIME or (root/name).lstat().st_nlink != 1:
        raise ValueError("invalid_media")
    return match[2], _load(root, name, _DOCUMENT, MAX_BYTES, "invalid_media")


def publish_video(root: Path, source: Path):
    if (source.is_symlink() or not source.is_file() or source.parent.parent.resolve() != root.resolve()
            or not 16 <= source.stat().st_size <= video.MAX_SIZE):
        raise ValueError("invalid_video")
    with source.open("rb") as f:
        checksum = _checksum(f)
    name = f"v3-video-{identity()}-{checksum}.mp4"
    source.replace(root/name)
    return name


def _checksum(stream):
    value = sha256()
    while chunk := stream.read(1 << 20):
        value.update(chunk)
    return value.hexdigest()


def video_info(root: Path, name: str, *, verify=True):
    match = _VIDEO.fullmatch(name)
    path = root/name
    if not match:
        raise ValueError("invalid_video")
    item = path.lstat()
    if not stat.S_ISREG(item.st_mode) or item.st_nlink != 1 or not 16 <= item.st_size <= video.MAX_SIZE:
        raise ValueError("invalid_video")
    if verify:
        with open(path, "rb", opener=lambda p, f: os.open(p, f | getattr(os, "O_NOFOLLOW", 0))) as stream:
            if _checksum(stream) != match[1]:
                raise ValueError("invalid_video")
    return item.st_size, match[1]


def read_chunk(root, name, offset):
    size, _ = video_info(root, name, verify=False)
    if type(offset) is not int or not 0 <= offset < size or offset % video.CHUNK:
        raise ValueError("invalid_offset")
    with open(root/name, "rb", opener=lambda p, f: os.open(p, f | getattr(os, "O_NOFOLLOW", 0))) as stream:
        stream.seek(offset)
        return stream.read(min(video.CHUNK, size-offset))


def render_voice(root: Path, payload, max_duration):
    return _publish(root, "voice", "wav", audio.normalize(payload, max_duration))


def _publish(root, kind, suffix, payload):
    name = f"v3-{kind}-{identity()}-{sha256(payload).hexdigest()}.{suffix}"
    temp = root / (name + ".part")
    try:
        with temp.open("xb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(root / name)
    finally:
        temp.unlink(missing_ok=True)
    return name


def load_image(root: Path, name: str) -> bytes:
    if _ORIGINAL.fullmatch(name):
        return _load(root, name, _ORIGINAL, MAX_IMAGE, "invalid_image")
    return _load(root, name, _NAME, MAX_IMAGE, "invalid_image")


def load_voice(root: Path, name: str) -> bytes:
    return audio.normalize(_load(root, name, _VOICE, audio.MAX_WAV, "invalid_audio"))


def _load(root, name, pattern, limit, error):
    expected = pattern.fullmatch(name)
    path = root / name
    if not expected or not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(error)
    with open(path, "rb", opener=lambda p, f: os.open(p, f | getattr(os, "O_NOFOLLOW", 0))) as stream:
        payload = stream.read(limit + 1)
    if len(payload) > limit or sha256(payload).hexdigest() != expected[1]:
        raise ValueError(error)
    return payload


def _expire_handles(db, before_ms):
    db.execute("DELETE FROM read_handles WHERE EXISTS (SELECT 1 FROM artifacts a "
               "WHERE a.s=read_handles.s AND a.id=read_handles.asset AND a.expires<=?)", (before_ms,))


def sweep(store, *, before_ms: int) -> int:
    """Only old, generated cache entries with no pending or ambiguous submission."""
    count = 0
    with store.write() as db:
        _expire_handles(db, before_ms)
    with store.read() as db:
        keep = {row[0] for row in db.execute(
            "SELECT asset FROM outbox WHERE asset!='' AND state IN ('pending','leased','submitting','uncertain')"
        )}
        for row in db.execute(
            "SELECT original,preview FROM artifacts a WHERE expires>=? OR EXISTS "
            "(SELECT 1 FROM presentations p JOIN outbox o ON p.s=o.s AND p.item=o.id "
            "WHERE p.s=a.s AND p.asset=a.id AND o.state IN ('pending','leased','submitting','uncertain'))",
            (before_ms,),
        ):
            keep.update(row)
    for file in store.root.glob("v3-*"):
        name = file.name.removesuffix(".part")
        if not any(p.fullmatch(name) for p in (_NAME, _VOICE, _VIDEO, _ORIGINAL, _DOCUMENT)) or file.name in keep:
            continue
        try:
            info = file.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_mtime_ns // 1_000_000 < before_ms:
                file.unlink()
                count += 1
        except FileNotFoundError:
            continue
    return count
