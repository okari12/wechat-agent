"""Read one local type-43 MP4 from an authenticated SDK row. No GUI or network access."""

from __future__ import annotations

import os
import re
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

from wechat_agent.v3.media.video import INBOUND_BYTES

from ..managed import _directory, _redirect
from . import records
from .inbound import check_account


def _video_id(full):
    # WeChat 4.x MediaDownloader.download_video uses the first 32-hex packed_info ID.
    # Never treat a filename, a message XML field or a remote URL as a local locator.
    packed = full.get("packed_info")
    if full.get("local_type") not in (43, "43") or not isinstance(packed, bytes) or len(packed) > 65536:
        return None
    match = re.search(rb"[0-9a-fA-F]{32}", packed)
    return match[0].decode().lower() if match else None


def _read(folder, name):
    path = folder / name
    before = path.lstat()
    if (not stat.S_ISREG(before.st_mode) or _redirect(before) or before.st_nlink != 1
            or not 16 <= before.st_size <= INBOUND_BYTES):
        return {}
    with path.open("rb") as stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            return {}
        data = stream.read(before.st_size + 1)
    after = path.lstat()
    if (len(data) != before.st_size or not os.path.samestat(before, after)
            or after.st_size != before.st_size or after.st_mtime_ns != before.st_mtime_ns):
        return None
    return {"video": data} if data[4:8] == b"ftyp" else {}


def local(chat, scope, row, full):
    if row.get("type") != "视频" or not (key := _video_id(full)):
        return {}
    try:
        account = Path(chat.account_dir)
        if not account.is_absolute() or not _directory(account):
            return {}
        base = account / "msg" / "video"
        if not _directory(base.parent) or not _directory(base):
            return {}
        when = datetime.fromtimestamp(int(full["create_time"]), timezone(timedelta(hours=8)))
        # Accept only the SDK root and a bounded set of month directories, never a user path.
        months = dict.fromkeys((when + timedelta(days=n)).strftime("%Y-%m") for n in (0, 1, -1))
        for folder in [*(base / month for month in months), base]:
            try:
                if not _directory(folder):
                    return {}
                result = _read(folder, key + ".mp4")
            except FileNotFoundError:
                continue
            check_account(chat, scope)
            current = records.native_row(chat, scope, row)
            if (not current or _video_id(current) != key or str(current["server_id"]) != str(full["server_id"])
                    or Path(chat.account_dir) != account or not all(map(_directory, (account, base.parent, base, folder)))):
                return {}
            return result
    except (KeyError, AttributeError, OSError, TypeError, ValueError, OverflowError):
        pass
    return None  # Bounded retry for a not-yet-local clip.
