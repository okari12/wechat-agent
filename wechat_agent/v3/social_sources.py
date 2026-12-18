"""Bind rich public metadata to the selected note or video episode, without executing page code."""
from __future__ import annotations

from dataclasses import replace
import json
import re
from urllib.parse import urlsplit

import httpx

from .public_http import episode, public_url, redact


def _text(value, limit=180):
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _public(value):
    if not isinstance(value, str) or not value:
        return ""
    try:
        return public_url("https:"+value if value.startswith("//") else value)
    except ValueError:
        return ""


def _note(page, raw, note_id):
    script = re.search(r"<script\b[^>]*>\s*window\.__INITIAL_STATE__\s*=\s*(\{[^<]*\})\s*;?\s*</script>", raw)
    if not script:
        return page
    obj = json.loads(re.sub(r":\s*undefined(?=\s*[,}])", ":null", script[1]))
    note = obj.get("noteData", {}).get("data", {}).get("noteData")
    if not note:
        notes = obj.get("note", {}).get("noteDetailMap", {})
        note = notes.get(note_id, {}).get("note")
    if not isinstance(note, dict) or (note.get("noteId") or note.get("id") or note_id) != note_id:
        return page
    title, text = _text(note.get("title")), _text(note.get("desc"), 6000)
    if not title and not text:
        return page
    pictures = []
    for item in (note.get("imageList") or [])[:16]:
        if isinstance(item, dict):
            links = item.get("infoList") or [{}]
            url = _public(item.get("url") or item.get("urlDefault") or links[-1].get("url"))
            if url and url not in pictures:
                pictures.append(url)
    video, duration = "", 0
    if note.get("type") == "video":
        source = note.get("video") or {}
        streams = source.get("media", {}).get("stream", {})
        for name in ("h264", "h265"):
            for item in (streams.get(name) or [])[:8]:
                video = _public(item.get("masterUrl"))
                if video:
                    break
            if video:
                break
        value = source.get("capa", {}).get("duration", 0)
        if type(value) in (int, float) and value > 0:
            duration = value/1000 if value > 10000 else value
    return replace(page, status="ok", title=title, text=text, channel="note",
                   images=tuple(pictures[:4]), video=video, duration=duration)


def _video(page, part, http, end, media):
    bvid, index = part
    api = "https://api.bilibili.com/x/"
    obj = http.metadata(f"{api}web-interface/view?bvid={bvid}", end)
    info = obj.get("data") or {}
    if obj.get("code") == -101:
        return type(page)("login_required", redact(page.url))
    if obj.get("code") != 0 or info.get("bvid") != bvid:
        return type(page)("restricted", redact(page.url))
    items = info.get("pages") or []
    selected = [row for row in items if row.get("page") == index]
    if not items and index == 1:
        selected = [info]
    if len(selected) != 1:
        return type(page)("unreadable", redact(page.url))
    row = selected[0]
    cid, duration = row.get("cid"), row.get("duration")
    duration = duration if type(duration) is int and duration > 0 else 0
    title, text = _text(info.get("title")), _text(info.get("desc"), 5800)
    if len(items) > 1:
        title = f"{title[:115]} · P{index} {_text(row.get('part'), 50)}"
    result = replace(page, url=redact(page.url), title=title, text=text, status="partial", channel="bilibili",
                     video="", images=(), duration=duration)
    if not media or type(cid) is not int or cid < 1:
        return result
    url = f"{api}player/playurl?bvid={bvid}&cid={cid}&qn=32&fnval=1&platform=html5"
    try:
        playback = http.metadata(url, end)
        parts = playback.get("data", {}).get("durl", [])
        if playback.get("code") == 0 and len(parts) == 1:
            candidate = _public(parts[0].get("url"))
            size = parts[0].get("size")
            if candidate:
                return replace(result, status="ok", video=candidate,
                               video_bytes=size if type(size) is int and size > 0 else 0)
    except (OSError, ValueError, TypeError, AttributeError, httpx.HTTPError, RecursionError):
        pass
    return result


def enrich(page, status, html, http, end, media):
    if status != 200 or page.status in ("restricted", "login_required") or page.channel == "video":
        return page
    p = urlsplit(page.url)
    part = episode(page.url)
    try:
        if part:
            return _video(page, part, http, end, media)
        note = re.fullmatch(r"/(?:discovery/item|item|explore)/([0-9a-fA-F]{16,32})/?", p.path)
        if note and p.hostname in ("www.xiaohongshu.com", "xiaohongshu.com", "www.rednote.com"):
            return _note(page, html, note[1])
    except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError, httpx.HTTPError, RecursionError):
        if part:
            return type(page)("unreadable", redact(page.url))
    return page
