"""Resolve only a matched native type-6 attachment. Only native WeChat can download a missing file."""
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
        name = Path(info.name)
        for leaf in (name.name, *(f"{name.stem}({i}){name.suffix}" for i in range(1, 4))):
            path = folder / leaf
            if path.parent != folder or path.is_symlink():
                return {}
            if path.is_file() and path.stat().st_size == info.size:
                data = verified(folder, path, {(info.size, info.checksum)})
                if data:
                    return {"1": data}
        return None
    except (TypeError, KeyError, OSError, AttributeError, OverflowError, ValueError):
        return None


def confirmed(row, path):
    info = card(row.get("content"))
    return bool(info and row.get("type") in ("文件", "文件/链接/卡片", "卡片") and info.name == path.name
                and info.size == path.stat().st_size and info.size <= MAX_BYTES
                and md5(path.read_bytes(), usedforsecurity=False).hexdigest() == info.checksum)


def download(desktop, stop, source, row, full, verified, *, timeout=4):
    """Request the selected native attachment once. Never open a document or follow a card URL."""
    import time

    from wechat_agent.v3.delivery.addressing import source_id

    from . import locate, records
    from .inbound import check_account

    info = card(full.get("content"))
    if not info or stop.is_set() or not desktop.ready():
        return None
    scope = desktop.scope
    bubble, _ = locate.visible(desktop, source_id(scope.key, source), document=info)
    if not bubble or stop.is_set():
        return {}
    if not desktop.controls.download(desktop, bubble):
        return {}
    deadline = time.monotonic() + timeout
    while not stop.is_set() and time.monotonic() < deadline:
        check_account(desktop.chat, scope)
        found = local(desktop.chat, row, full, verified)
        if found is not None:
            current = records.native_row(desktop.chat, scope, row)
            if (not current or str(current.get("server_id")) != str(full["server_id"])
                    or card(current.get("content")) != info):
                return {}
            return found
        stop.wait(.15)
    return {}


def plausible(path):
    """Cheap independent transport check. Full parsing stays on the isolated server."""
    from zipfile import BadZipFile, ZipFile
    ext = extension(path.name)
    data = path.read_bytes()
    if ext == "pdf":
        return data.startswith(b"%PDF-") and data.rstrip().endswith(b"%%EOF")
    if ext in ("docx", "xlsx"):
        try:
            with ZipFile(path) as archive:
                marker = "word/document.xml" if ext == "docx" else "xl/workbook.xml"
                return (data.startswith(b"PK\x03\x04") and marker in archive.namelist()
                        and "[Content_Types].xml" in archive.namelist())
        except BadZipFile:
            return False
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return False
    return bool(text and "\0" not in text and not text.startswith(("%PDF-", "MZ", "PK\x03\x04")))
