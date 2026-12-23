"""Retrieve verified public image formats or a fresh export from the bound WeChat preview."""
from __future__ import annotations

import os
import stat
from hashlib import md5, sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.delivery.transfer import Unavailable
from wechat_agent.v3.media.library import MAX_BATCH, MAX_BYTES

from ..managed import RecordFiles, _redirect, message_anchors
from . import clips, documents, records
from .desktop import _matches
from .inbound import _aliases, check_account
from .messages import numeric, row_key, source_key
from .preview import PhotoSource


class _InPlace:
    """Guard the existing viewer even when the foreground changes during a native call."""

    def __init__(self, ui, title):
        self.ui, self.title = ui, title

    def __getattr__(self, name):
        return getattr(self.ui, name)

    def ensure_window(self, *, wake):
        return not wake and self.ui.ensure_window(wake=False)

    def current_chat(self):
        return self.title if _matches((self.ui.current_chat() or "").strip(), self.title) else ""

    def open_chat(self, *args, **kwargs):
        return False


class BoundPreview:
    def __init__(self, gui, title):
        self.gui, self.title = gui, title

    def __getattr__(self, name):
        return getattr(self.gui, name)

    def _get_uia(self):
        return _InPlace(self.gui._get_uia(), self.title)


def _verified(folder, path, checks, *, photo=None, receipt=None):
    if not path or not checks:
        return None
    try:
        path = Path(path)
        if path.parent != folder:
            return None
        before = path.lstat()
        if (not stat.S_ISREG(before.st_mode) or _redirect(before) or before.st_nlink != 1
                or not 0 < before.st_size <= MAX_BYTES):
            return None
        with path.open("rb") as f:
            if not os.path.samestat(before, os.fstat(f.fileno())):
                return None
            data = f.read(MAX_BYTES + 1)
        if len(data) != before.st_size or before != path.lstat():
            return None
        if (len(data), md5(data, usedforsecurity=False).hexdigest()) in checks:
            return data
        if (photo and receipt and receipt == (photo.export_id, sha256(data).digest())
                and photo.check_jpeg(data)):
            return data
    except OSError:
        return None


class Capture:
    def __init__(self, chat, scope, root, *, viewer=None, alias=lambda k: k, verify=None, download=None):
        self.chat, self.scope = chat, scope
        self.root, self.viewer, self.alias = root, viewer, alias
        self.verify, self.download = verify, download

    def __call__(self, source, paths, *, missing_video=None, expected_clip=None):
        try:
            check_account(self.chat, self.scope)
            recent = self.chat.get_messages(self.scope.peer, limit=256)
            matches = []
            for i, row in enumerate(recent or ()):
                try:
                    if any(self.alias(key) == source for key in (row_key(row), *_aliases(row))):
                        matches.append(i)
                except Rejected:
                    continue
            if len(matches) != 1:
                return None
            index = matches[0]
            row = recent[index]
            full = records.native_row(self.chat, self.scope, row)
            sid = numeric(full.get("server_id")) if full else ""
            if not full or not sid:
                return None
            if source.startswith("wx:") and source_key(sid) != source:
                return None
            if self.verify and not self.verify(source, dict(row, server_id=sid)):
                return None
            check_account(self.chat, self.scope)
            if paths == ("video",):
                if not self.verify or (expected_clip and clips.identity(full) != expected_clip):
                    return Unavailable("target_changed")
                result = clips.local(self.chat, self.scope, row, full, missing=missing_video)
                check_account(self.chat, self.scope)
                return result if self.verify(source, dict(row, server_id=sid)) else Unavailable("target_changed")
            if paths == ("1",) and self.scope.kind == "group" and documents.card(full.get("content")):
                if not self.verify:
                    return {}
                result = documents.local(self.chat, row, full, _verified)
                if result is None and self.download:
                    result = self.download(source, row, full, _verified)
                check_account(self.chat, self.scope)
                return result if self.verify(source, dict(row, server_id=sid)) else {}
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            if _redirect(self.root.lstat()):
                return {}
            with TemporaryDirectory(prefix="record-", dir=self.root) as name:
                folder = Path(name).resolve()
                if row.get("type") == "图片" and paths == ("1",):
                    result = self._photo(row, sid, folder)
                elif row.get("type") in ("聊天记录", "文件/链接/卡片", "卡片"):
                    result = self._record(full, sid, paths, folder, message_anchors(recent, index))
                else:
                    return {}
                check_account(self.chat, self.scope)
                return result
        except Rejected as exc:
            return Unavailable(str(exc))

    def _photo(self, row, sid, folder):
        if not self.viewer:
            return Unavailable("not_downloaded")
        body = {"conversationId": self.scope.peer, "serverMsgId": sid}
        anchors = {}
        src = PhotoSource.resolve(self.chat, body, row, records.content, anchors=anchors)
        if not src:
            return None
        preview = self.viewer(anchors)
        if not preview:
            return None
        try:
            path = preview.photo(src, folder)
        except TimeoutError:
            return Unavailable("timeout")
        raw = _verified(folder, path, src.checks, photo=src, receipt=getattr(preview, "verified_export", None))
        if raw:
            return {"1": raw}
        if reason := _failure(preview):
            return Unavailable(reason)
        return None

    def _record(self, full, sid, paths, folder, anchors):
        record = records.record(records.content(full.get("content")))
        if not record or not set(paths) <= record.images.keys():
            return {}
        result, used = {}, 0
        files = RecordFiles.from_row(self.chat, self.scope.peer, full, sid)
        if files:
            skip = record.images.keys() - set(paths)
            for key, path in files.read(record, folder, None, {}, skip=skip):
                data = _verified(folder, path, record.images[key])
                if data and used + len(data) <= MAX_BATCH:
                    result[key] = data
                    used += len(data)
                path.unlink(missing_ok=True)
        if self.viewer and len(result) != len(paths):
            check_account(self.chat, self.scope)
            preview = self.viewer(anchors)
            if not preview:
                return result or None
            preview.accepted.update((record.images.keys() - set(paths)) | result.keys())
            for possible, path in preview.export(record, folder):
                for key in possible:
                    if key in paths and key not in result:
                        data = _verified(folder, path, record.images[key])
                        if data and used + len(data) <= MAX_BATCH:
                            result[key] = data
                            preview.accepted.add(key)
                            used += len(data)
                if len(result) == len(paths):
                    break
            if len(result) < len(paths) and (reason := _failure(preview)):
                return Unavailable(reason, result)
        return result or None


def _failure(preview):
    stats = getattr(preview, "stats", {})
    for key, reason in (("deadline", "timeout"), ("not_visible", "offscreen"), ("stale_preview", "stale_preview"),
                        ("mismatch", "invalid_file"), ("no_file", "not_downloaded")):
        if stats.get(key):
            return reason
