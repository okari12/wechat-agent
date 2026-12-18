"""Bounded XML reads from the authorized SDK. The sender cannot provide a native file path."""
from __future__ import annotations

from io import BytesIO

from ..managed import ForwardRecord

LIMIT = 120_000


def content(value):
    if isinstance(value, str):
        return value if len(value) <= LIMIT else ""
    if not isinstance(value, bytes) or len(value) > 4 * LIMIT:
        return ""
    if value.startswith(b"\x28\xb5\x2f\xfd"):
        try:
            import zstandard
            with zstandard.ZstdDecompressor(max_window_size=8192).stream_reader(BytesIO(value)) as source:
                value = source.read(4 * LIMIT + 1)
        except Exception:
            return ""
    try:
        return content(value.decode("utf-8"))
    except UnicodeDecodeError:
        return ""


def record(raw):
    if not raw or "<!" in raw.replace("<![CDATA[", ""):
        return None
    return ForwardRecord.parse(raw)


def incomplete(item):
    def flatten(rows):
        for entry in rows:
            yield entry
            yield from flatten(entry.children)
    entries = tuple(flatten(item.entries))
    return (len(entries) >= 512 or sum(e.kind == "2" for e in entries) > len(item.paths)
            or any(e.kind == "17" and not e.children for e in entries))


def native_row(chat, scope, row):
    """Require the same room, platform ID and local slot before reading the full body."""
    server = str(row.get("server_id") or "")
    if not server.isdecimal() or not server.isascii() or server.startswith("0") or not row.get("local_id"):
        return None
    try:
        full = chat.get_message_row(scope.peer, row["local_id"], shard=row.get("shard"))
    except Exception:
        return None
    if (not full or str(full.get("server_id")) != server
            or any(str(full[k]) != str(row[k]) for k in ("local_id", "shard", "create_time")
                   if k in full and k in row and full[k] is not None)):
        return None
    return full


def expand(chat, scope, row):
    """Only native cards can be expanded. Never turn embedded titles into user input."""
    if row.get("type") not in ("文件/链接/卡片", "聊天记录", "卡片"):
        return row
    raw = content(row.get("content"))
    if not raw or len(raw) > LIMIT:
        return row
    if record(raw) is not None or row.get("type") == "聊天记录":
        full = native_row(chat, scope, row)
        if full:
            candidate = content(full.get("content"))
            item = record(candidate)
            if item and item.entries:
                raw = candidate
    return dict(row, content=raw)
