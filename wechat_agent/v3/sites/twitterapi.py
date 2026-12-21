"""Pure decoding for the optional TwitterAPI.io contract. Public identities come from bound IDs only."""

from __future__ import annotations

from urllib.parse import urlsplit

from ..contracts import MAX_VIDEO_CANDIDATES
from ..excerpts import article as article_text
from ..external import Result
from ..public_http import public_url
from ..public_reader import Page
from .requests import MediaScope, RequestProfile


def valid_id(value):
    return (
        isinstance(value, str)
        and value.isascii()
        and value.isdecimal()
        and 1 <= len(value) <= 20
    )


def article_id(url):
    u = urlsplit(url)
    if u.hostname not in (
        "x.com",
        "twitter.com",
        "www.x.com",
        "www.twitter.com",
        "mobile.x.com",
        "mobile.twitter.com",
    ):
        return ""
    path = u.path.strip("/").split("/")
    return path[-1] if path[:-1] == ["i", "article"] and valid_id(path[-1]) else ""


def _handle(user):
    name = user.get("userName") or user.get("username") or ""
    if (
        not isinstance(name, str)
        or not 1 <= len(name) <= 15
        or not name.isascii()
        or not all(ch.isalnum() or ch == "_" for ch in name)
    ):
        return ""
    return name


def _denied(record):
    return any(
        record.get(k) not in (False, 0, None)
        for k in (
            "protected",
            "isProtected",
            "isPrivate",
            "isUnavailable",
            "isSuspended",
            "unavailable",
        )
    )


def lookup(data, requested):
    user = data.get("data") or data.get("user") or {}
    if (
        _denied(user)
        or _handle(user).casefold() != requested.casefold()
        or not valid_id(user.get("id"))
    ):
        return Result("access_wall")
    return Result("ok", target=user["id"])


def _article_body(art):
    contents = art.get("contents") or (art.get("content") or {}).get("blocks") or []
    blocks = (
        [row.get("text") if isinstance(row, dict) else row for row in contents[:500]]
        if isinstance(contents, list)
        else []
    )
    body = "\n".join(b for b in blocks if isinstance(b, str) and b.strip())
    full = body or art.get("plain_text") or art.get("text") or art.get("body")
    text, clipped = article_text(full or art.get("preview_text"))
    return text, "partial" if clipped or not full else "ok"


def article(data, requested):
    obj = data.get("article") or data.get("data") or data
    if obj.get("article"):
        obj = obj["article"]
    bound = obj.get("tweet_id") or obj.get("tweetId") or obj.get("id")
    if (
        _denied(obj)
        or _denied(obj.get("author") or {})
        or bound
        and str(bound) != requested
        or data.get("status") in ("error", "failed")
    ):
        return Result("access_wall")
    text, status = _article_body(obj)
    if not text:
        return Result("empty_result")
    page = Page(
        status,
        "https://x.com/i/article/" + requested,
        (obj.get("title") or "")[:180],
        text,
        "twitterapi_io",
    )
    return Result("ok", (page,), primary=True)


def _media_path(parsed):
    parts = parsed.path.split("/")
    if (
        parsed.hostname == "video.twimg.com"
        and len(parts) >= 5
        and parts[1] in ("ext_tw_video", "amplify_video", "tweet_video")
        and valid_id(parts[2])
        and parts[3] == "vid"
    ):
        parts[2] = "media-id"
        return "/".join(parts)
    return ""


def _video(item):
    info = item.get("video_info") or {}
    clips = []
    for row in (item.get("variants") or info.get("variants") or [])[:16]:
        if (
            not isinstance(row, dict)
            or row.get("content_type", "video/mp4") != "video/mp4"
        ):
            continue
        try:
            url = public_url(row.get("url"))
            u = urlsplit(url)
            if (
                u.hostname == "video.twimg.com"
                and u.scheme == "https"
                and u.path.endswith(".mp4")
            ):
                clips.append((int(row.get("bitrate") or 0), url))
        except (TypeError, ValueError):
            continue
    duration = info.get("duration_millis") or item.get("duration_millis")
    seconds = duration / 1000 if type(duration) is int and duration > 0 else 0
    return tuple(dict.fromkeys(url for _, url in sorted(clips, reverse=True)))[
        :MAX_VIDEO_CANDIDATES
    ], seconds


def _media(row, photo):
    entities = row.get("extendedEntities") or row.get("entities") or {}
    items = entities.get("media") or row.get("media") or []
    images, positions, clips, seconds = [], [], (), 0
    for index, item in enumerate(items[:4], 1):
        if not isinstance(item, dict):
            continue
        if item.get("type") in ("animated_gif", "video") and not clips:
            clips, seconds = _video(item)
        if item.get("type") == "photo":
            try:
                url = photo(
                    item.get("media_url_https")
                    or item.get("media_url")
                    or item.get("url")
                )
            except (TypeError, ValueError):
                continue
            if url and url not in images:
                images.append(url)
                positions.append(index)
    return tuple(images), tuple(positions), min(4, len(items)), clips, seconds


def _page(row, photo, owner):
    user = row.get("author") or {}
    name = _handle(user)
    if (
        not name
        or not valid_id(row.get("id"))
        or _denied(user)
        or _denied(row)
        or owner
        and user.get("id") != owner
    ):
        return None
    url = f"https://x.com/{name}/status/{row['id']}"
    images, positions, slots, clips, duration = _media(row, photo)
    art = row.get("article") or {}
    text, status = _article_body(art or row)
    if not text and not images and not clips:
        return None
    scope = MediaScope(
        url,
        ("pbs.twimg.com", "video.twimg.com"),
        images + clips,
        RequestProfile(resource=_media_path),
    )
    return Page(
        status,
        url,
        (art.get("title") or name)[:180],
        text,
        "twitterapi_io",
        images=images,
        image_ordinals=positions,
        image_slots=slots,
        duration=duration,
        video=clips[0] if clips else "",
        video_candidates=clips,
        media_scope=scope,
    )


def posts(data, photo, *, post="", owner=""):
    rows = data.get("tweets") or (data.get("data") or {}).get("tweets") or []
    if data.get("status") in ("error", "failed") or not isinstance(rows, list):
        return Result("result_unknown")
    seen, pages = set(), []
    for row in rows[:10]:
        if not isinstance(row, dict) or post and row.get("id") != post:
            continue
        try:
            page = _page(row, photo, owner)
        except (ValueError, TypeError, AttributeError, KeyError):
            continue
        if page and page.url not in seen:
            seen.add(page.url)
            pages.append(page)
    cursor = (
        data.get("next_cursor", "")
        if pages and not post and data.get("has_next_page", True)
        else ""
    )
    code = "ok" if pages else "access_wall" if rows else "empty_result"
    return Result(code, tuple(pages), cursor, owner, primary=True)
