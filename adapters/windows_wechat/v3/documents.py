"""Resolve only a matched native type-6 attachment. No search, download, or UI fallback."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import md5
from pathlib import Path
from xml.etree import ElementTree

from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.documents.formats import MAX_BYTES, extension

from ..managed import _directory
from .records import content


@dataclass(frozen=True)
class Card:
    name: str
    size: int
    checksum: str


def card(raw):
    text = content(raw).strip()
    if not text.startswith("<") and ":\n" in text:
        text = text.partition(":\n")[2]
    if not text or "<!" in text.replace("<![CDATA[", ""):
        return None
    try:
        root = ElementTree.fromstring(text)
        item = root if root.tag == "appmsg" else root.find("appmsg")
        if item is None or item.findtext("type", "").strip() != "6":
            return None
        name = item.findtext("title", "").strip()
        ext = extension(name)
        claimed = item.findtext("appattach/fileext", "").strip().lower()
        length = item.findtext("appattach/totallen", "")
        if (claimed and claimed != ext or not length.isascii() or not length.isdecimal()
                or not 0 < int(length) <= MAX_BYTES or Path(name).name != name):
            return None
        checksum = (item.findtext("md5") or item.findtext("appattach/md5") or "").strip().lower()
        if len(checksum) != 32 or len(bytes.fromhex(checksum)) != 16:
            return None
        return Card(name, int(length), checksum)
    except (Rejected, ValueError, ElementTree.ParseError):
        return None


def local(chat, row, full, verified):
    info = card(full.get("content"))
    if not info or row.get("type") not in ("文件", "文件/链接/卡片", "卡片"):
        return {}
    try:
        folder = Path(chat.account_dir)
        if not folder.is_absolute() or not _directory(folder):
            return {}
        month = datetime.fromtimestamp(int(row["create_time"]), timezone(timedelta(hours=8))).strftime("%Y-%m")
        for component in ("msg", "file", month):
            folder = folder / component
            if not _directory(folder):
                return None
        path = folder / info.name
        if path.parent != folder or path.stat().st_size != info.size:
            return None
        data = verified(folder, path, {(info.size, info.checksum)})
        return {"1": data} if data else None
    except (TypeError, KeyError, OSError, AttributeError, OverflowError, ValueError):
        return None


def confirmed(row, path):
    info = card(row.get("content"))
    return bool(info and row.get("type") in ("文件", "文件/链接/卡片", "卡片") and info.name == path.name
                and info.size == path.stat().st_size and info.size <= MAX_BYTES
                and md5(path.read_bytes(), usedforsecurity=False).hexdigest() == info.checksum)
