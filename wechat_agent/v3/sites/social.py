"""Bind rich public metadata to the selected note or video episode, without executing page code."""
from __future__ import annotations

import json
import re
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import httpx

from ..context.excerpts import article
from ..contracts import MAX_SHARE_IMAGES, MAX_VIDEO_CANDIDATES
from ..web.http import Unsafe, public_url
from .registry import Adapter
from .requests import MOBILE, RequestProfile


def _browser_target(url):
    from wechat_agent.tools.public_share import public_target
    return public_target(url)


def episode(url):
    p = urlsplit(url)
    if p.hostname not in ("bilibili.com", "www.bilibili.com", "m.bilibili.com"):
        return None
    ident = re.fullmatch(r"/(?:video/)?(BV[A-Za-z0-9]{10})/?", p.path)
    if not ident:
        return None
    return ident[1], _part(p) or 1


def _part(p):
    parts = parse_qs(p.query, keep_blank_values=True).get("p")
    if parts is None:
        return None
    if len(parts) != 1 or not re.fullmatch(r"[1-9][0-9]{0,4}", parts[0]):
        raise Unsafe("invalid_episode")
    return int(parts[0])


def _landing(current, url):
    """Never silently change the selected episode across a short URL or mobile redirect."""
    previous, landed = urlsplit(current), urlsplit(url)
    src, dst = episode(current), episode(url)
    if not dst or src and src[0] != dst[0]:
        raise Unsafe("invalid_episode")
    requested = _part(previous)
    if requested is not None and _part(landed) not in (None, requested):
        raise Unsafe("invalid_episode")
    return landed._replace(query=f"p={requested or dst[1]}").geturl() if requested else redact(url)


def redact(value):
    public = public_url(value)
    specific = episode(public)
    part = _part(urlsplit(public)) if urlsplit(public).hostname == "b23.tv" else specific and specific[1]
    query = f"p={part}" if part and part != 1 else ""
    return urlsplit(public)._replace(query=query).geturl()


def _text(value, limit=180):
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _fmt_count(value):
    if value is None or value == "" or isinstance(value, bool):
        return ""
    if isinstance(value, str):
        raw = value.strip()
        if not raw or not raw.isdigit():
            return raw[:16]
        value = int(raw)
    if isinstance(value, (int, float)):
        n = int(value)
        if n < 0:
            return ""
        return f"{n / 10000:.1f}万" if n >= 10000 else str(n)
    return ""


def _stats(*pairs):
    return " ｜ ".join(f"{label}{val}" for label, raw in pairs if (val := _fmt_count(raw)))


def _public(value):
    if not isinstance(value, str) or not value:
        return ""
    try:
        return public_url("https:"+value if value.startswith("//") else value)
    except ValueError:
        return ""


def _urls(values, limit=MAX_VIDEO_CANDIDATES):
    if not isinstance(values, (list, tuple)):
        return ()
    return tuple(dict.fromkeys(url for v in values[:64] if (url := _public(v))))[:limit]


_NOTE = re.compile(r"/(?:discovery/item|item|explore)/([0-9a-fA-F]{16,32})/?")


def _note_path(p):
    if p.hostname not in ("xhslink.com", "www.xhslink.com") and (match := _NOTE.fullmatch(p.path)):
        return "/explore/public-note" if len(match[1]) == 24 and not match[1].isdecimal() else p.path
    return ""


def _note(page, raw, *, metadata, media):
    note_id = _NOTE.fullmatch(urlsplit(page.url).path)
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
    if not isinstance(note, dict) or (note.get("noteId") or note.get("id")) != note_id:
        return page
    title = _text(note.get("title"))
    raw_desc = note.get("desc")
    cleaned_desc = raw_desc.replace("[话题]#", "") if isinstance(raw_desc, str) else raw_desc
    text, shortened = article(cleaned_desc)
    if not title and not text:
        return page
    user = note.get("user") or {}
    author = _text(user.get("nickName") or user.get("nickname"), 60)
    interact = note.get("interactInfo") or {}
    stats = _stats(("👍", interact.get("likedCount")), ("⭐", interact.get("collectedCount")),
                   ("💬", interact.get("commentCount")))
    meta = f"📕 小红书 · {author or '小红书作者'}" + (f"（{stats}）" if stats else "") if (author or stats) else ""
    pictures, live_videos = [], []
    for idx, item in enumerate((note.get("imageList") or [])[:16], 1):
        if isinstance(item, dict):
            links = item.get("infoList") or [{}]
            url = _public(item.get("url") or item.get("urlDefault") or links[-1].get("url"))
            if url and url not in pictures:
                pictures.append(url)
            if item.get("livePhoto") and isinstance(st := item.get("stream"), dict):
                lv = []
                for name in ("h264", "h265"):
                    for entry in (st.get(name) or [])[:4]:
                        if isinstance(entry, dict):
                            lv.append(entry.get("masterUrl"))
                            lv.extend(_urls(entry.get("backupUrls")))
                if lv_urls := _urls(lv):
                    live_videos.append((idx, lv_urls))
    streams_found, duration = [], 0
    if note.get("type") == "video":
        source = note.get("video") or {}
        streams = source.get("media", {}).get("stream", {})
        for name in ("h264", "h265"):
            for item in (streams.get(name) or [])[:8]:
                if isinstance(item, dict):
                    streams_found.append(item.get("masterUrl"))
                    streams_found.extend(_urls(item.get("backupUrls")))
        value = source.get("capa", {}).get("duration") or source.get("media", {}).get("video", {}).get("duration")
        if type(value) in (int, float) and value > 0:
            duration = value/1000 if value > 10000 else value
    clips = _urls(streams_found)
    return replace(page, status="partial" if shortened else "ok", title=title, text=text, channel="note", meta=meta,
                   images=tuple(pictures[:MAX_SHARE_IMAGES]), video=clips[0] if clips else "",
                   video_candidates=clips, videos=tuple(live_videos[:MAX_SHARE_IMAGES]), duration=duration)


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
    author = _text((info.get("owner") or {}).get("name"), 60)
    dur_str = f"{duration // 60}:{duration % 60:02d}" if duration > 0 else ""
    stat = info.get("stat") or {}
    stats = _stats(("▶ ", stat.get("view")), ("👍 ", stat.get("like")),
                   ("🪙 ", stat.get("coin")), ("⭐ ", stat.get("favorite")))
    head = (f"📺 B站 · UP主「{author or 'UP主'}」" + (f"（时长 {dur_str}）" if dur_str else "")) if (author or dur_str or stats) else ""
    meta = "\n".join(p for p in (head, stats) if p)
    result = replace(page, title=title, text=text, status="partial", channel="bilibili", meta=meta,
                     video="", images=(), duration=duration)
    if not media or type(cid) is not int or cid < 1:
        return result
    url = f"{api}player/playurl?bvid={bvid}&cid={cid}&qn=32&fnval=1&platform=html5"
    try:
        playback = metadata(url)
        parts = playback.get("data", {}).get("durl", [])
        if playback.get("code") == 0 and len(parts) == 1:
            clips = _urls((parts[0].get("url"), *_urls(parts[0].get("backup_url"))))
            size = parts[0].get("size")
            if clips:
                return replace(result, status="ok", video=clips[0], video_candidates=clips,
                               video_bytes=size if type(size) is int and size > 0 else 0)
    except (OSError, ValueError, TypeError, AttributeError, httpx.HTTPError, RecursionError):
        pass
    return result


def _video_id(p):
    pieces = p.path.strip("/").split("/")
    if pieces[:-1] not in (["share", "video"], ["video"], ["note"]):
        return ""
    ident = pieces[-1]
    return ident if ident.isascii() and ident.isdecimal() and 10 <= len(ident) <= 20 else ""


def _douyin_path(p):
    ident = _video_id(p)
    return "/share/video/public-id/" if len(ident) == 19 and ident.startswith("7") else ""


def _douyin_landing(initial, redirected):
    src, dst = urlsplit(initial), urlsplit(redirected)
    ident = _video_id(dst)
    if src.hostname == "v.douyin.com" and dst.hostname in ("iesdouyin.com", "www.iesdouyin.com", "www.douyin.com") and ident:
        return dst._replace(path=f"/share/video/{ident}/", query="", fragment="").geturl()
    return redirected


def _douyin(page, raw, *, metadata, media):
    ident = _video_id(urlsplit(page.url))
    start = re.search(r"<script\b[^>]*>\s*window\._ROUTER_DATA\s*=\s*", raw)
    if not ident or not start:
        return page
    state, end = json.JSONDecoder().raw_decode(raw, start.end())
    if not raw[end:].lstrip().removeprefix(";").lstrip().startswith("</script>"):
        return page
    data = state["loaderData"]["video_(id)/page"]["videoInfoRes"]
    if data.get("status_code", 0) not in (0, "0"):
        return type(page)("restricted", page.url)
    item = data["item_list"][0]
    if str(item.get("aweme_id", "")) != ident:
        return type(page)("unreadable", page.url)
    author = _text((item.get("author") or {}).get("nickname"), 80)
    stat = item.get("statistics") or {}
    stats = _stats(("👍", stat.get("digg_count")), ("💬", stat.get("comment_count")),
                   ("⭐", stat.get("collect_count")))
    meta = f"🎵 抖音 · {author or '抖音作者'}" + (f"（{stats}）" if stats else "") if (author or stats) else ""
    text, clipped = article(item.get("desc"))
    video = item.get("video") or {}
    images = []
    for picture in (item.get("images") or [])[:24]:
        if isinstance(picture, dict) and (links := _urls(picture.get("url_list"))):
            images.append(links[0])
    cover = _urls((video.get("cover") or {}).get("url_list"), 1)
    clips = _urls((video.get("play_addr") or {}).get("url_list"))
    duration = video.get("duration") or item.get("duration")
    seconds = duration / 1000 if type(duration) in (int, float) and duration > 0 else 0
    return replace(page, channel="douyin", status="partial" if clipped or not text else "ok", meta=meta,
                   title=author, text=text, images=_urls(images, MAX_SHARE_IMAGES) or cover, duration=seconds,
                   video=clips[0] if clips else "", video_candidates=clips)


RULES = {
    "wechat": (
        Adapter(("mp.weixin.qq.com",), request_profile=RequestProfile(MOBILE), media_hosts=("*.qpic.cn",)),
    ),
    "bilibili": (
        Adapter(("bilibili.com", "*.bilibili.com", "b23.tv"), revision=2, extract=_video, citation=redact,
                request_profile=RequestProfile(redirect=_landing),
                media_hosts=("*.bilivideo.com", "*.bilivideo.cn", "*.hdslb.com"),
                api="https://api.bilibili.com/", duration=("bilibili", 300)),
        Adapter(("api.bilibili.com", "bilivideo.com", "*.bilivideo.com", "*.bilivideo.cn", "*.hdslb.com"),
                referer="https://www.bilibili.com/"),
    ),
    "xiaohongshu": (
        Adapter(("www.xiaohongshu.com", "xiaohongshu.com", "www.rednote.com", "rednote.com",
                 "xhslink.com", "www.xhslink.com"), revision=2, extract=_note, browser_target=_browser_target,
                request_profile=RequestProfile(MOBILE, ("xsec_token",), _note_path),
                media_hosts=("*.xhscdn.com", "*.xhscdn.net")),
        Adapter(("*.xhscdn.com", "*.xhscdn.net"), referer="https://www.xiaohongshu.com/"),
    ),
    "douyin": (
        Adapter(("douyin.com", "www.douyin.com", "v.douyin.com", "iesdouyin.com", "www.iesdouyin.com"),
                extract=_douyin,
                request_profile=RequestProfile(MOBILE, resource=_douyin_path, redirect=_douyin_landing),
                media_hosts=("aweme.snssdk.com", "*.douyinvod.com", "*.douyinpic.com")),
    ),
    "weibo": (
        Adapter(("weibo.com", "www.weibo.com", "m.weibo.cn"), browser_target=_browser_target),
        Adapter(("passport.weibo.com",), login=True),
    ),
}
