"""Read only the bound type-43 MP4. A disk miss can request one foreground download."""
from __future__ import annotations

import os
import re
import stat
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.delivery.addressing import member_id, source_id
from wechat_agent.v3.media.video import INBOUND_BYTES

from ..managed import _directory, _redirect
from . import locate, records
from .inbound import check_account, directory
from .messages import decode, numeric, source_key
from .preview import video_preview


def identity(full):
    # Match the SDK's first packed_info ID. Never interpret a message field as a path.
    packed = full.get("packed_info")
    sid = numeric(full.get("server_id"))
    if (sid and full.get("local_type") in (43, "43") and isinstance(packed, bytes) and len(packed) <= 65536
            and (match := re.search(rb"[0-9a-fA-F]{32}", packed))):
        return sid, match[0].decode().lower()


def _same(chat, scope, row, account, expected):
    check_account(chat, scope)
    return Path(chat.account_dir) == account and identity(records.native_row(chat, scope, row) or {}) == expected


def _find(account, created, key):
    base = account / "msg" / "video"
    if not account.is_absolute() or not _directory(account):
        raise Rejected("invalid_file")
    try:
        if not _directory(base.parent) or not _directory(base):
            raise Rejected("invalid_file")
    except FileNotFoundError:
        return None
    when = datetime.fromtimestamp(int(created), timezone(timedelta(hours=8)))
    months = dict.fromkeys((when + timedelta(days=n)).strftime("%Y-%m") for n in (0, 1, -1))
    for folder in [*(base / month for month in months), base]:
        path = folder / (key + ".mp4")
        try:
            if not _directory(folder):
                raise Rejected("invalid_file")
            info = path.lstat()
        except FileNotFoundError:
            continue
        # WeChat 4.x deduplicates repeated videos in msg/video with NTFS hard links (st_nlink > 1).
        if not stat.S_ISREG(info.st_mode) or _redirect(info) or info.st_size > INBOUND_BYTES:
            raise Rejected("invalid_file")
        return path, info


def _stamp(found):
    path, info = found
    return path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def local(chat, scope, row, full, *, missing=None):
    if row.get("type") != "视频" or not (expected := identity(full)):
        return {}
    try:
        account = Path(chat.account_dir)
        args = account, full["create_time"], expected[1]
        found = _find(*args)
        if found:
            path, before = found
            if before.st_size < 16:
                return None
            with path.open("rb") as stream:
                if not os.path.samestat(before, os.fstat(stream.fileno())):
                    return {}
                header = stream.read(16)
                if header[4:8] != b"ftyp" or not 16 <= int.from_bytes(header[:4], "big") <= before.st_size:
                    return None  # Preallocated or incomplete header. No UI retry for an existing file.
                data = header + stream.read(before.st_size - len(header) + 1)
            after = _find(*args)
            if not after or _stamp(after) != _stamp(found) or len(data) != before.st_size:
                return None
        if not _same(chat, scope, row, account, expected):
            return {}
        if found:
            return {"video": data}
    except PermissionError:
        return None  # WeChat may still be writing under an exclusive handle.
    except (KeyError, AttributeError, OSError, TypeError, ValueError, OverflowError):
        return {}
    return missing(chat, scope, row, full) if missing else None


def download(desktop, stop, row, full, *, timeout=13):
    """The exclusive preview lane owns this call. Do not scroll, switch or retry clicks."""
    try:
        return _download(desktop, stop, row, full, time.monotonic() + timeout)
    except (Rejected, OSError):
        return {}


def _download(desktop, stop, row, full, deadline):
    chat, scope, expected = desktop.chat, desktop.scope, identity(full)
    if not expected or stop.is_set() or not desktop.ready():
        return {}
    account = Path(chat.account_dir)
    source = source_key(expected[0])
    message = decode(scope, row, directory(chat, scope, check_account(chat, scope)))
    if not message or message.kind != "video":
        return {}
    bubble, _ = locate.visible(desktop, source_id(scope.key, source), sender=member_id(scope.key, message.actor))
    if not bubble or bubble.source != source or not locate.is_video(bubble.node):
        return {}

    def valid():
        return (not stop.is_set() and time.monotonic() < deadline
                and _same(chat, scope, row, account, expected))

    args = account, full["create_time"], expected[1]
    with video_preview(desktop.gui):
        if not valid():
            return {}
        action = desktop.controls.menu(desktop, bubble, {"下载", "Download"}, video_guard=valid)
        if action not in ("selected", "opened"):
            return {}
        previous = None
        while not stop.is_set() and time.monotonic() < deadline:
            check_account(chat, scope)
            if Path(chat.account_dir) != account:
                return {}
            try:
                found = _find(*args)
                stamp = _stamp(found) if found and found[1].st_size >= 16 else None
                if stamp and stamp == previous:
                    result = local(chat, scope, row, full)
                    if result is not None:
                        return result if valid() else {}
                previous = stamp
            except PermissionError:  # WeChat may still hold its exclusive output handle.
                previous = None
            stop.wait(max(0, min(.25, deadline - time.monotonic())))
    return {}
