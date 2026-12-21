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
        except Exception:  # noqa: BLE001 - optional native codec can raise backend-specific errors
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
    if (server and (not server.isdecimal() or not server.isascii() or server.startswith("0"))) or not row.get("local_id"):
        return None
    try:
        full = chat.get_message_row(scope.peer, row["local_id"], shard=row.get("shard"))
    except Exception:  # noqa: BLE001 - a failed desktop lookup cannot establish row identity
        return None
    if not full:
        return None
    detail_id = str(full.get("server_id") or "")
    if (not detail_id.isascii() or not detail_id.isdecimal() or detail_id.startswith("0") or len(detail_id) > 23
            or (server and detail_id != server)
            or (not server and any(full.get(k) is None or row.get(k) is None
                                   for k in ("local_id", "create_time")))
            or (not server and full.get("shard") != row.get("shard"))
            or any(str(full[k]) != str(row[k]) for k in ("local_id", "shard", "create_time", "sender_username")
                   if k in full and k in row and full[k] is not None)):
        return None
    return full


def expand(chat, scope, row):
    """Recover only matched native metadata. Never promote a nested title or sender."""
    if (scope.kind == "group" and row.get("type") in ("文本", "引用", "文件/链接/卡片", "卡片")
            and "@" in content(row.get("content")) and not (row.get("source") or row.get("msgsource"))):
        full = native_row(chat, scope, row)
        if full and (source := full.get("source") or full.get("msgsource")):
            row = dict(row, source=source)
    if row.get("type") == "图片" and not row.get("server_id"):
        full = native_row(chat, scope, row)
        return dict(row, server_id=full["server_id"]) if full else row
    if row.get("type") == "文件":
        full = native_row(chat, scope, row)
        return dict(row, content=content(full.get("content"))) if full else row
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


def material(item):
    """Keep text and media in one address space, even for nested or unavailable items."""
    def lines(entries):
        for entry in entries:
            value = {"2": "[图片]", "4": "[视频]", "17": "[嵌套聊天记录] " + entry.title}.get(
                entry.kind, entry.desc or entry.title)
            if value:
                yield f"{entry.path} [{entry.sender}] {value}"
            yield from lines(entry.children)

    text = "[转发聊天记录] " + item.title[:180] + "\n" + "\n".join(lines(item.entries))
    if len(text) > 65536:
        text = text[:32700] + "\n…（中间省略）…\n" + text[-32700:]
    return text
