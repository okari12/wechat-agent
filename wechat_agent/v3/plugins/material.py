"""Pinned UTF-8 Markdown with one level of explicitly declared local references."""

from __future__ import annotations

import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from ..contracts import Rejected, digest

_ROOT = Path(__file__).resolve().parent / "guides"
_LIMIT = 8192
_LINK = re.compile(r"\[[^\[\]<>]+\]\(([a-z][a-z0-9_-]{0,48}\.md)\)")


def _read(name, checksum):
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,48}\.md", name):
        raise Rejected("invalid_skill")
    path = _ROOT / name
    try:
        if _ROOT.is_symlink() or path.is_symlink() or not path.is_file() or path.resolve().parent != _ROOT:
            raise Rejected("invalid_skill")
        with path.open("rb") as source:
            data = source.read(_LIMIT + 1)
        if len(data) > _LIMIT:
            raise Rejected("invalid_skill")
        data = data.replace(b"\r\n", b"\n")
        if sha256(data).hexdigest() != checksum:
            raise Rejected("invalid_skill")
        return data.decode("utf-8").strip()
    except (OSError, UnicodeError, RuntimeError):
        raise Rejected("invalid_skill") from None


@dataclass(frozen=True)
class Guide:
    version: int
    files: tuple[tuple[str, str], ...]

    def fingerprint(self):
        return digest(self.version, self.files)

    def load(self, entry):
        allowed = dict(self.files)
        seen = set()

        def expand(name):
            if name in seen or name not in allowed or len(seen) >= 4:
                raise Rejected("invalid_skill")
            seen.add(name)
            lines = []
            for line in _read(name, allowed[name]).splitlines():
                link = _LINK.fullmatch(line)
                if link and name == entry:
                    lines.append(expand(link[1]))
                elif any(marker in line for marker in ("[", "]", "<", ">", "://", "\x00")):
                    raise Rejected("invalid_skill")
                else:
                    lines.append(line)
            return "\n".join(lines)

        text = expand(entry)
        if not text or len(text.encode("utf-8")) > _LIMIT:
            raise Rejected("invalid_skill")
        return text
