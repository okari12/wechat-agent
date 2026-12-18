"""Private generated image cache. Never walk the WeChat archive or follow a link."""
from __future__ import annotations

from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import re
import stat

from .contracts import identity

MAX_IMAGE = 4 * 1024 * 1024
_NAME = re.compile(r"v3-(?:report|sticker)-[0-9a-f]{32}-([0-9a-f]{64})\.png")


def render_image(root: Path, payload: bytes, *, sticker=False) -> str:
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
    kind = "sticker" if sticker else "report"
    name = f"v3-{kind}-{identity()}-{sha256(payload).hexdigest()}.png"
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
    expected = _NAME.fullmatch(name)
    path = root / name
    if not expected or not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("invalid_image")
    with open(path, "rb", opener=lambda p, f: os.open(p, f | getattr(os, "O_NOFOLLOW", 0))) as stream:
        payload = stream.read(MAX_IMAGE + 1)
    if len(payload) > MAX_IMAGE or sha256(payload).hexdigest() != expected[1]:
        raise ValueError("invalid_image")
    return payload


def sweep(store, *, before_ms: int) -> int:
    """Only old, generated cache entries with no pending or ambiguous submission."""
    count = 0
    with store.read() as db:
        keep = {row[0] for row in db.execute(
            "SELECT asset FROM outbox WHERE asset!='' AND state IN ('pending','leased','submitting','uncertain')"
        )}
    for file in store.root.glob("v3-*.png*"):
        if not _NAME.fullmatch(file.name.removesuffix(".part")) or file.name in keep:
            continue
        try:
            info = file.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_mtime_ns // 1_000_000 < before_ms:
                file.unlink()
                count += 1
        except FileNotFoundError:
            continue
    return count
