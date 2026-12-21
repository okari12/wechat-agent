"""Host-side size, disclosure and format checks for both inbound and generated documents."""
from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from ..contracts import Rejected, encode
from ..policy import egress

MIME = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pdf": "application/pdf", "txt": "text/plain", "csv": "text/csv",
}
MAX_BYTES = 4 << 20
MAX_BATCH = 12 << 20
MAX_FILES = 4
PARSER = Path(__file__).with_name("parser.py")
_DEVICES = {"CON", "PRN", "AUX", "NUL", *(f"{base}{n}" for base in ("COM", "LPT") for n in "123456789¹²³")}


def extension(name):
    if (not isinstance(name, str) or not name.isprintable() or not 1 < len(name) <= 120
            or any(c in name for c in "/\\:") or name.startswith(".")):
        raise Rejected("invalid_media")
    stem, dot, ext = name.rpartition(".")
    if (not dot or not stem.strip() or ext.lower() not in MIME or any(c in name for c in '<>"|?*')
            or stem.split(".")[0].strip().upper() in _DEVICES):
        raise Rejected("invalid_media")
    return ext.lower()


def decode(ext, raw, *, worker=PARSER, args=()):
    if ext not in MIME or not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_BYTES:
        raise Rejected("invalid_media")
    try:
        with TemporaryDirectory(prefix="v3-decode-") as temp:
            child = subprocess.run(
                [sys.executable, "-I", "-B", str(worker.resolve()), ext, *args],
                input=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8, cwd=temp, check=False,
                env={"HOME": temp, "TMPDIR": temp, "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"},
            )
    except (OSError, subprocess.TimeoutExpired):
        raise Rejected("media_limit") from None
    if child.returncode == 4:
        raise Rejected("service_unavailable")
    if child.returncode or not child.stdout or len(child.stdout) > MAX_BYTES:
        raise Rejected("invalid_media")
    return child.stdout


@dataclass(frozen=True)
class Document:
    ext: str
    size: int
    content: dict

    @property
    def info(self):
        meta = {"format": self.ext, "bytes": self.size}
        if sheets := self.content.get("sheets"):
            return dict(meta, sheets=len(sheets), rows=[len(t)-1 for t in sheets])
        return dict(meta, **{("pages" if self.ext == "pdf" else "sections"): len(self.content["parts"])})

    def private(self):
        return set().union(*(egress.Egress.bind("", rows=t).withheld for t in self.content.get("sheets", ())))

    def project(self, limits, focus):
        if focus == "metadata":
            return self.info
        if sheets := self.content.get("sheets"):
            number = focus.removeprefix("sheet:") if focus.startswith("sheet:") else "1"
            if not number.isdecimal() or not 1 <= int(number) <= len(sheets):
                raise Rejected("invalid_arguments", field="focus")
            header, *rows = sheets[int(number)-1]
            data = rows[limits or slice(0, 10)][:30]
            while data and len(encode(data)) > 5000:
                data.pop()
            return dict(self.info, sheet=int(number), header=header, data=data)
        parts = self.content["parts"]
        if self.ext == "pdf":
            if limits and limits.start >= len(parts):
                raise Rejected("invalid_arguments", field="range")
            text = "\n".join(parts[limits or slice(0, 1)][:5])
        else:
            text = "\n".join(parts)
            if limits and limits.start >= len(text):
                raise Rejected("invalid_arguments", field="range")
            text = text[limits or slice(None)]
        return dict(self.info, text=text[:6000], truncated=len(text) > 6000)


def inspect(ext, raw):
    try:
        data = json.loads(decode(ext, raw))
    except (RecursionError, json.JSONDecodeError, UnicodeError):
        raise Rejected("invalid_media") from None
    if egress.redact(data) != data:
        raise Rejected("policy_denied")
    result = Document(ext, len(raw), data)
    for sheet in data.get("sheets", ()):
        if len(encode(sheet[0])) > 1600:
            raise Rejected("media_limit")
    return result
