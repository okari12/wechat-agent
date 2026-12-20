"""Bind rich public metadata to the selected note or video episode, without executing page code."""
from __future__ import annotations

from dataclasses import replace
import json
import re
from urllib.parse import parse_qs, urlsplit

import httpx

from ..excerpts import article
from ..public_http import Unsafe, public_url
from .registry import Adapter


def _browser_target(url):
    from wechat_agent.tools.public_share import public_target
    return public_target(url)


def _render(url, *, timeout):
    from wechat_agent.tools.public_share import render_public_share
    return render_public_share(url, timeout=timeout, active_python=True)


def episode(url):
    p = urlsplit(url)
    if p.hostname not in ("bilibili.com", "www.bilibili.com", "m.bilibili.com"):
        return None
    ident = re.fullmatch(r"/(?:video/)?(BV[A-Za-z0-9]{10})/?", p.path)
    if not ident:
        return None
    parts = parse_qs(p.query, keep_blank_values=True).get("p", ["1"])
    if len(parts) != 1 or not re.fullmatch(r"[1-9][0-9]{0,4}", parts[0]):
        raise Unsafe("invalid_episode")
    return ident[1], int(parts[0])


def redact(value):
    public = public_url(value)
    specific = episode(public)
    query = f"p={specific[1]}" if specific and specific[1] != 1 else ""
    return urlsplit(public)._replace(query=query).geturl()


def _text(value, limit=180):
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _public(value):
    if not isinstance(value, str) or not value:
        return ""
    try:
        return public_url("https:"+value if value.startswith("//") else value)
    except ValueError:
        return ""


def _note(page, raw, *, metadata, media):
    note_id = re.fullmatch(r"/(?:discovery/item|item|explore)/([0-9a-fA-F]{16,32})/?", urlsplit(page.url).path)
    if not note_id:
        return page
    note_id = note_id[1]
    script = re.search(r"<script\b[^>]*>\s*window\.__INITIAL_STATE__\s*=\s*(\{[^<]*\})\s*;?\s*</script>", raw)
    if not script:
        return page
    obj = json.loads(re.sub(r":\s*undefined(?=\s*[,}])", ":null", script[1]))
    note = obj.get("noteData", {}).get("data", {}).get("noteData")
    if isinstance(note, dict) and (note.get("noteId") or note.get("id")) != note_id:
        note = None
    if not note:
        notes = obj.get("note", {}).get("noteDetailMap", {})
        note = notes.get(note_id, {}).get("note")
    if not isinstance(note, dict) or (note.get("noteId") or note.get("id") or note_id) != note_id:
        return page
    title = _text(note.get("title"))
    text, shortened = article(note.get("desc"))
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
    return replace(page, status="partial" if shortened else "ok", title=title, text=text, channel="note",
                   images=tuple(pictures[:4]), video=video, duration=duration)


def _video(page, raw, *, metadata, media):
    part = episode(page.url)
    if not part:
        return page
    try:
        return _selected_video(page, part, metadata, media)
    except (ValueError, OSError, TypeError, AttributeError, KeyError, IndexError, httpx.HTTPError, RecursionError):
        return type(page)("unreadable", page.url)


def _selected_video(page, part, metadata, media):
    bvid, index = part
    api = "https://api.bilibili.com/x/"
    obj = metadata(f"{api}web-interface/view?bvid={bvid}")
    info = obj.get("data") or {}
    if obj.get("code") == -101:
        return type(page)("login_required", page.url)
    if obj.get("code") != 0 or info.get("bvid") != bvid:
        return type(page)("restricted", page.url)
    items = info.get("pages") or []
    selected = [row for row in items if row.get("page") == index]
    if not items and index == 1:
        selected = [info]
    if len(selected) != 1:
        return type(page)("unreadable", page.url)
    row = selected[0]
    cid, duration = row.get("cid"), row.get("duration")
    duration = duration if type(duration) is int and duration > 0 else 0
    title, text = _text(info.get("title")), _text(info.get("desc"), 5800)
    if len(items) > 1:
        title = f"{title[:115]} · P{index} {_text(row.get('part'), 50)}"
    result = replace(page, title=title, text=text, status="partial", channel="bilibili",
                     video="", images=(), duration=duration)
    if not media or type(cid) is not int or cid < 1:
        return result
    url = f"{api}player/playurl?bvid={bvid}&cid={cid}&qn=32&fnval=1&platform=html5"
    try:
        playback = metadata(url)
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


RULES = {
    "bilibili": (
        Adapter(("bilibili.com", "*.bilibili.com", "b23.tv"), extract=_video, citation=redact,
                api="https://api.bilibili.com/", duration=("bilibili", 300)),
        Adapter(("api.bilibili.com", "bilivideo.com", "*.bilivideo.com"), referer="https://www.bilibili.com/"),
    ),
    "xiaohongshu": (
        Adapter(("www.xiaohongshu.com", "xiaohongshu.com", "www.rednote.com"),
                extract=_note, browser_target=_browser_target, render=_render),
        Adapter(("*.xhscdn.com", "*.xhscdn.net"), referer="https://www.xiaohongshu.com/"),
    ),
    "weibo": (
        Adapter(("weibo.com", "www.weibo.com", "m.weibo.cn"), browser_target=_browser_target, render=_render),
        Adapter(("passport.weibo.com",), login=True),
    ),
}
