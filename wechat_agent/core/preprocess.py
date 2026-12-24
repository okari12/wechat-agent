"""Deterministic Raw (Bronze) -> Silver preprocessing, reference resolution, and read-time folding.

Design invariants:
1. Silver (`normalized_messages`) preserves a strict 1:1 mapping per raw message (never merges
   records on write, preserving exact analytics, svrid lookup, and actor attribution).
2. Reference resolution (`svrid`) is strictly scoped to `(scope_id, account_id)` — NEVER searches
   across groups or DMs.
3. Forwarded chat logs (`type=19`) are explicitly tagged as untrusted forwarded content and
   bounded in depth/items/length; outer `actor` is never replaced by forwarded names.
4. Read-time folding (`fold_ambient_messages_for_view`) is a pure presentation transform used
   only when rendering ambient context to prevent spam floods from crowding out real context.
"""

from __future__ import annotations

import html
import re
import sqlite3
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

from wechat_agent.core.links import ShareCard

TZ_CN = timezone(timedelta(hours=8))
PARSER_VERSION: int = 2
MAX_RAW_PAYLOAD_CHARS: int = 120_000
MAX_FORWARD_ITEMS: int = 160
MAX_FORWARD_SCAN: int = 512
MAX_FORWARD_CHARS: int = 6_000
MAX_FORWARD_DEPTH: int = 4
MAX_QUOTE_FORWARD_CHARS: int = 6_400


@dataclass(frozen=True)
class ParsedInbound:
    msg_type: str               # text | image | sticker | quote | card | forward | file | system
    content: str
    refer_svrid: str = ""
    refer_fallback: str = ""
    refer_sender_name: str = ""
    parse_status: str = "ok"
    forward_images: int = 0
    card: ShareCard | None = None
    forward_paths: tuple[str, ...] = ()


def _xml_text(elem: ET.Element | None, path: str) -> str:
    if elem is None:
        return ""
    node = elem.find(path)
    if node is None or node.text is None:
        return ""
    return html.unescape(node.text).strip()


def _tag_fallback(fragment: str, tag: str) -> str:
    m = re.search(rf"<{tag}>(.*?)</{tag}>", fragment, re.S)
    if not m:
        return ""
    val = re.sub(r"^<!\[CDATA\[(.*)\]\]>$", r"\1", m.group(1).strip(), flags=re.S)
    return html.unescape(val).strip()


def _fmt_size(size_str: str) -> str:
    try:
        n = int(size_str)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n} B"


def _record_info(node: ET.Element | None) -> ET.Element | None:
    """Unwrap only structured nodes. Unescaping a complete document corrupts literal text."""
    for _ in range(4):
        if node is None:
            return None
        if node.tag == "recordinfo":
            return node
        child = node.find("recordinfo")
        if child is not None:
            return child
        wrapper = node.find("recorditem")
        if wrapper is not None:
            node = wrapper
            continue
        raw = (node.text or "").strip()
        for _ in range(2):
            if not raw.startswith("&"):
                break
            raw = html.unescape(raw).strip()
        if not raw.startswith("<") or "<!DOCTYPE" in raw or len(raw) > MAX_RAW_PAYLOAD_CHARS:
            return None
        try:
            node = ET.fromstring(raw)
        except (ET.ParseError, ValueError):
            return None
    return None


def _parse_recorditem_xml(node: ET.Element | None) -> tuple[list[str], tuple[str, ...]]:
    """Scan image positions independently of the display budget. Positions are 1-based."""
    lines: list[str] = []
    paths: list[str] = []
    scanned = used = 0
    clipped = False

    def walk(info: ET.Element | None, parent: str = "", depth: int = 0) -> None:
        nonlocal scanned, used, clipped
        if info is None:
            return
        for index, item in enumerate(info.findall("datalist/dataitem"), 1):
            if scanned >= MAX_FORWARD_SCAN:
                clipped = True
                return
            scanned += 1
            path = f"{parent}.{index}" if parent else str(index)
            dtype = (item.get("datatype") or "").strip()
            who = _xml_text(item, "sourcename")[:64] or "群友"
            when = _xml_text(item, "sourcetime")[:32]
            desc = _xml_text(item, "datadesc")
            title = _xml_text(item, "datatitle")
            nested = None
            if dtype == "17":
                if depth < MAX_FORWARD_DEPTH:
                    nested = _record_info(item.find("recordxml"))
                    if nested is None:
                        nested = item.find("recordinfo")
                body = "[嵌套聊天记录] " + (title or "聊天记录")
                if nested is not None:
                    body += f"（共{len(nested.findall('datalist/dataitem'))}条）"
                else:
                    body += " " + (desc or "（未展开）")
                    clipped |= depth >= MAX_FORWARD_DEPTH
            elif dtype == "2":
                paths.append(path)
                body = f"[图片]（图{len(paths)}，位置 {path}）"
            elif dtype == "4":
                body = "[视频]"
            elif dtype == "5":
                link = _xml_text(item, "link") or _xml_text(item, "weburlitem/link")
                body = f"[链接] {title or desc}" + (f" ({link[:140]})" if link else "")
            elif dtype == "8":
                body = f"[文件] {title or desc}"
            else:
                body = desc or title
            if body:
                label = f"{when} {who}" if when else who
                line = "  " * depth + f"[{label}] " + body[:280]
                if len(lines) < MAX_FORWARD_ITEMS and used + len(line) + 1 <= MAX_FORWARD_CHARS:
                    lines.append(line)
                    used += len(line) + 1
                else:
                    clipped = True
            if nested is not None:
                walk(nested, path, depth + 1)

    walk(_record_info(node))
    if clipped:
        lines.append("...（转发记录过长，已截断）")
    return lines, tuple(paths)


def parse_wechat_appmsg_xml(raw_xml: str, *, _depth: int = 0) -> ParsedInbound | None:
    """Parse WeChat appmsg XML into structured Silver fields without losing svrid/URL/items."""
    if _depth > 2:
        return None
    raw = (raw_xml or "")[:MAX_RAW_PAYLOAD_CHARS].strip()
    if not raw:
        return None
    xml_start = raw.find("<msg")
    if xml_start < 0:
        xml_start = raw.find("<appmsg")
    if xml_start < 0:
        return None
    fragment = raw[xml_start:]
    # WeChat sometimes embeds `<?xml version="1.0"?>` INSIDE `<msg>` (e.g. `<msg><?xml version="1.0"?><appmsg>`),
    # which causes ElementTree.fromstring to raise ParseError unless stripped first.
    clean_fragment = re.sub(r"<\?xml[^?]*\?>", "", fragment)

    appmsg: ET.Element | None = None
    try:
        root = ET.fromstring(clean_fragment)
        appmsg = root if root.tag == "appmsg" else root.find("appmsg")
    except Exception:
        appmsg = None

    app_type = _xml_text(appmsg, "type") or _tag_fallback(fragment, "type")
    title = _xml_text(appmsg, "title") or _tag_fallback(fragment, "title")
    des = _xml_text(appmsg, "des") or _tag_fallback(fragment, "des")
    url = _xml_text(appmsg, "url") or _tag_fallback(fragment, "url")
    appname = _xml_text(appmsg, "sourcedisplayname") or _tag_fallback(fragment, "sourcedisplayname")

    # Type 57: Quoted reply (引用回复)
    if app_type == "57":
        refer_svrid = _xml_text(appmsg, "refermsg/svrid") or _tag_fallback(fragment, "svrid")
        refer_type = _xml_text(appmsg, "refermsg/type")
        refer_name = _xml_text(appmsg, "refermsg/displayname") or _tag_fallback(fragment, "displayname")
        refer_raw = appmsg.findtext("refermsg/content", "") if appmsg is not None else ""
        refer_raw = refer_raw.strip() or _tag_fallback(fragment, "content")
        if refer_raw.startswith("&lt;"):
            refer_raw = html.unescape(refer_raw)

        if refer_type == "3":
            refer_clean = "[图片]"
        elif refer_type == "43":
            refer_clean = "[视频]"
        elif refer_type == "47":
            refer_clean = "[表情包]"
        elif "<msg" in refer_raw or "<appmsg" in refer_raw:
            nested = parse_wechat_appmsg_xml(refer_raw, _depth=_depth + 1)
            refer_clean = nested.content if nested else "[引用卡片]"
        else:
            refer_clean = refer_raw

        max_ref_len = MAX_QUOTE_FORWARD_CHARS if refer_clean.startswith("[转发聊天记录") else 1000
        refer_short = refer_clean[:max_ref_len]
        who = f"{refer_name}：" if refer_name else ""
        fallback = f"{who}{refer_short}".strip() if refer_short else ""
        return ParsedInbound(
            msg_type="quote",
            content=title or "",
            refer_svrid=refer_svrid,
            refer_fallback=fallback,
            refer_sender_name=refer_name,
        )

    # Type 19 (or Type 40 oversized wrapper for 19): Forwarded chat history (合并转发聊天记录)
    if app_type == "19" or (app_type == "40" and (_xml_text(appmsg, "realinnertype") or _tag_fallback(fragment, "realinnertype")) == "19"):
        recorditem = appmsg.find("recorditem") if appmsg is not None else None
        items, paths = _parse_recorditem_xml(recorditem)
        header = f"[转发聊天记录（随本消息收到的外部内容）] {title[:180]}".strip()
        if items:
            body = "\n".join(items)
        elif des:
            body = des[:800]
        else:
            body = ""
        text = f"{header}\n{body}".strip() if body else header
        # The adapter supplies local handles separately. Never use paths from forwarded content.
        return ParsedInbound(msg_type="forward", content=text, forward_paths=paths,
                             forward_images=len(paths) if items else body.count("[图片]"))

    # Type 6 / 74: File attachment (文件；微信 4.x 先落 type=74 传输态再落 type=6)
    if app_type in ("6", "74"):
        totallen = _xml_text(appmsg, "appattach/totallen") or _tag_fallback(fragment, "totallen")
        sz = _fmt_size(totallen)
        meta = f"（{sz}）" if sz else ""
        return ParsedInbound(msg_type="file", content=f"[文件] {title}{meta}".strip())

    # Share cards (Xiaohongshu, Bilibili, Zhihu, WeChat articles, mini-programs, etc.)
    if title or url or des:
        label = f"[{appname}分享]" if appname else "[分享卡片]"
        lines = [f"{label} {title}".strip()]
        if des and des != title:
            lines.append(f"摘要：{des[:400]}")
        if url and not url.startswith("https://support.weixin.qq.com/"):
            lines.append(f"链接：{url}")
        card = ShareCard.from_fields(
            _xml_text(appmsg, "url"), _xml_text(appmsg, "title"), _xml_text(appmsg, "des"),
        )
        return ParsedInbound(msg_type="card", content="\n".join(lines), card=card)

    return None


def preprocess_inbound(
    *,
    fallback_text: str,
    raw_msg_type: str,
    raw_payload: str,
    has_media: bool,
    media_kind: str = "",
) -> ParsedInbound:
    """Convert a Raw inbound envelope into normalized Silver fields."""
    # Never parse user-typed plain text as WeChat AppMsg XML (prevents forged refer_svrid/aliases)
    kind = (raw_msg_type or "").strip().lower()
    is_plain_text = kind in ("文本", "text", "legacy_text", "1")
    if not is_plain_text and raw_payload and ("<msg" in raw_payload or "<appmsg" in raw_payload):
        parsed = parse_wechat_appmsg_xml(raw_payload)
        if parsed is not None:
            is_card_type = kind in ("49", "card", "appmsg", "link") or "链接" in kind or "卡片" in kind
            if parsed.msg_type != "card" or is_card_type:
                return parsed

    # Legacy fallback: adapter already sent parsed text
    clean = (fallback_text or "").strip()
    if raw_msg_type in ("图片", "image") or (has_media and media_kind == "image"):
        return ParsedInbound(msg_type="image", content=clean or "[图片]")
    if raw_msg_type in ("动画表情", "sticker") or (has_media and media_kind == "sticker"):
        return ParsedInbound(msg_type="sticker", content=clean or "[表情包]")
    if raw_msg_type in ("视频", "video"):
        return ParsedInbound(msg_type="video", content=clean or "[视频]")
    if raw_msg_type in ("语音", "voice"):
        return ParsedInbound(msg_type="voice", content=clean or "[语音]")
    return ParsedInbound(msg_type="text", content=clean)


def resolve_safe_media_path(media_root: Path, raw_path: str) -> Path | None:
    """Resolve `raw_path` and verify it stays strictly inside `media_root` (blocks sibling-prefix/symlinks)."""
    text = (raw_path or "").strip()
    if not text:
        return None
    try:
        root = media_root.resolve()
        target = Path(text).resolve()
        if not target.is_relative_to(root):
            return None
        if not target.is_file():
            return None
        return target
    except (OSError, ValueError):
        return None


def resolve_reference_in_scope(
    conn: sqlite3.Connection,
    *,
    scope_id: str,
    account_id: str,
    refer_svrid: str,
) -> tuple[str, str, str, str, str]:
    """Resolve a quoted `refer_svrid` STRICTLY within `(account_id, scope_id)`.

    Returns `(refer_event_id, refer_summary, refer_media_id, refer_media_path, refer_media_mime)`.
    NEVER performs cross-scope or cross-account lookup.
    """
    svrid = (refer_svrid or "").strip()
    if not svrid:
        return "", "", "", "", ""

    row = conn.execute(
        """
        SELECT event_id, sender_name, msg_type, content, media_id, media_path, media_mime, media_summary
        FROM normalized_messages
        WHERE account_id = ? AND scope_id = ? AND server_msg_id = ?
        ORDER BY id DESC LIMIT 1
        """,
        (account_id or "", scope_id, svrid),
    ).fetchone()

    if row is None:
        return "", "", "", "", ""

    who = str(row["sender_name"] or "群友")
    content = str(row["content"] or "").strip()
    media_id = str(row["media_id"] or "")
    media_path = str(row["media_path"] or "")
    media_mime = str(row["media_mime"] or "")
    media_summary = str(row["media_summary"] or "").strip()

    if str(row["msg_type"]) == "forward":
        media_id = media_path = media_mime = ""
    if str(row["msg_type"]) == "file":
        summary = f"{who}：{content[:300]}" if content else f"{who}：[文件 #{media_id}]"
    elif media_id:
        desc = f": {media_summary}" if media_summary else ""
        summary = f"{who}：[图片 #{media_id}{desc}]"
        if content and content not in ("[图片]", "[用户发送了一张图片]"):
            summary += f" {content[:200]}"
    else:
        max_len = MAX_QUOTE_FORWARD_CHARS if str(row["msg_type"] or "") == "forward" else 1000
        summary = f"{who}：{content[:max_len]}"
    return str(row["event_id"]), summary, media_id, media_path, media_mime


def _can_fold_row(row: dict[str, Any]) -> bool:
    """Only fold consecutive plain-text non-bot messages with no @, command, quote, or media."""
    if row.get("is_bot"):
        return False
    if row.get("media_id") or row.get("refer_summary"):
        return False
    content = str(row.get("content") or "").strip()
    if not content or len(content) > 60:
        return False
    if content.startswith("/") or "@" in content:
        return False
    return True


def _render_single_ambient_line(row: dict[str, Any]) -> str:
    ts_val = float(row.get("source_time") or row.get("created_at") or 0.0)
    ts = datetime.fromtimestamp(ts_val, TZ_CN).strftime("%H:%M") if ts_val > 0 else "--:--"
    name = str(row.get("sender_name") or row.get("sender_id") or "群友")
    if int(row.get("is_bot") or 0) == 1:
        name = f"{name}(我)"
    content = str(row.get("content") or "").strip()
    media_id = str(row.get("media_id") or "")
    media_summary = str(row.get("media_summary") or "").strip()
    refer_summary = str(row.get("refer_summary") or "").strip()

    parts: list[str] = []
    if media_id:
        desc = f": {media_summary}" if media_summary else ""
        parts.append(f"[图片 #{media_id}{desc}]")
        if content and content not in ("[图片]", "[用户发送了一张图片]"):
            parts.append(content)
    elif content:
        parts.append(content)
    if refer_summary:
        parts.append(f"(引用 {refer_summary[:140]})")

    body = " ".join(parts).strip()
    return f"[{ts} {name}] {body}" if body else ""


def fold_ambient_messages_for_view(
    rows: Sequence[dict[str, Any]],
    *,
    max_output: int = 20,
) -> list[str]:
    """Read-time presentation folding: collapse consecutive identical spam while keeping order."""
    lines: list[str] = []
    i = 0
    n = len(rows)
    while i < n:
        row = rows[i]
        if not _can_fold_row(row):
            line = _render_single_ambient_line(row)
            if line:
                lines.append(line)
            i += 1
            continue

        norm = re.sub(r"\s+", "", str(row.get("content") or "").strip()).lower()
        j = i + 1
        while j < n and _can_fold_row(rows[j]):
            cand_norm = re.sub(r"\s+", "", str(rows[j].get("content") or "").strip()).lower()
            if cand_norm != norm:
                break
            j += 1

        group = rows[i:j]
        if len(group) == 1:
            line = _render_single_ambient_line(row)
            if line:
                lines.append(line)
        else:
            ts_val = float(group[-1].get("source_time") or group[-1].get("created_at") or 0.0)
            ts = datetime.fromtimestamp(ts_val, TZ_CN).strftime("%H:%M") if ts_val > 0 else "--:--"
            raw_text = str(row.get("content") or "").strip()
            seen_ids: list[str] = []
            display_names: list[str] = []
            for r in group:
                sid_key = str(r.get("sender_id") or r.get("sender_name") or "群友")
                nm = str(r.get("sender_name") or r.get("sender_id") or "群友")
                if sid_key not in seen_ids:
                    seen_ids.append(sid_key)
                    display_names.append(nm)
            if len(seen_ids) == 1:
                lines.append(f"[{ts} {display_names[0]}] {raw_text} (×{len(group)})")
            else:
                who_str = ", ".join(display_names[:5])
                if len(display_names) > 5:
                    who_str += f" 等{len(display_names)}人"
                suffix = f" (共{len(group)}条)" if len(group) > len(seen_ids) else ""
                lines.append(f"[{ts} {who_str}] {raw_text}{suffix}")
        i = j

    return lines[-max_output:]


def enforce_media_disk_quota(
    media_dir: Path,
    *,
    max_bytes: int = 500 * 1024 * 1024,
    max_age_s: float = 7 * 86400.0,
    protected: set[str] | None = None,
    min_age_s: float = 0.0,
) -> int:
    """Prune expired or over-quota media files (oldest first). Returns deleted file count."""
    if not media_dir.is_dir():
        return 0
    now = time.time()
    files: list[tuple[float, int, Path]] = []
    deleted = reserved = 0
    for p in media_dir.iterdir():
        if not p.is_file():
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        if (protected and p.name in protected) or now - st.st_mtime < min_age_s:
            reserved += st.st_size
            continue
        if max_age_s > 0 and (now - st.st_mtime) > max_age_s:
            try:
                p.unlink(missing_ok=True)
                deleted += 1
            except OSError:
                pass
            continue
        files.append((st.st_mtime, st.st_size, p))

    if max_bytes > 0:
        files.sort(key=lambda item: item[0])  # oldest first
        total = reserved + sum(sz for _, sz, _ in files)
        for _, sz, p in files:
            if total <= max_bytes:
                break
            try:
                p.unlink(missing_ok=True)
                total -= sz
                deleted += 1
            except OSError:
                pass
    return deleted
