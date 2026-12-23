"""Project public pages to observations, preserving coverage, original positions and source identity."""

from __future__ import annotations

import re
import time
from urllib.parse import urlsplit

from ..activity import diagnostics
from ..context.excerpts import ARTICLE_CHARS, clean, clip, excerpt
from ..contracts import MAX_SHARE_IMAGES, digest
from ..persistence.storage import trace
from ..policy.egress import redact as safe_text
from ..sites.services import excludes_x, is_x
from . import clips as web_clips
from . import passages as public_passages
from . import screening as share_review
from .http import Unsafe, redact
from .navigation import page_links, register
from .reader import Page


def record_request(turn, run, url, provider, start, *, status=None, error=""):
    # Only the final host is eligible for logging. Keep transport diagnostics out of Page and its cache.
    try:
        host = urlsplit(url).hostname
    except ValueError:
        host = None
    ms = int((time.monotonic() - start) * 1000)
    with turn.store.write() as db:
        trace(db, run["s"], run["id"], "web", error or "response", turn.clock(),
              detail={"provider": provider, "host": host, "http_status": status, "ms": ms})


def explain(reply):
    code = reply["safe_code"]
    if not reply.get("items") and code in diagnostics.WHY and code not in ("ok", "policy_denied"):
        reply.setdefault("hint", diagnostics.WHY[code] + "。可换词或换其他来源再查；查不到就直接说明，别瞎猜。")
    return reply


def _citation(url, sites=None):
    """Never copy a query string, a private-looking path or a model-supplied URL."""
    parsed = urlsplit(redact(url))
    if (
        len(parsed.path) > 120
        or len(parsed.hostname) > 96
        or not re.fullmatch(r"[/a-zA-Z0-9_.-]+", parsed.path)
        or re.search(
            r"(?:token|secret|key|login|wxid_|sk-|invite|callback|[a-z0-9_-]{28})", parsed.path, re.IGNORECASE
        )
    ):
        return parsed.hostname
    return sites.citation_url(url) if sites else parsed.geturl()


def collect(public, pairs, attempts, *, search, primary=False, visual=False, cached=None, native_images=()):
    items, candidates, gaps, pages = [], [], [], {}
    end = time.monotonic() + public.timeout
    video = not search and len(pairs) == 1 and (public.access.clip or public.auto_clip and bool(pairs[0][1].video))
    live_clips = not search and len(pairs) == 1 and public.auto_clip and bool(pairs[0][1].videos) and not public.access.clip_denial
    images = not video or public.album and pairs[0][1].images and not public.access.denial
    denied_x = excludes_x(public.routes.request)
    # Preserve original positions across pages and across restarts, not across independent links.
    source_key = "search" if search else pairs[0][0]
    offset = public.offsets.get(source_key, 0)
    for ref, page in pairs:
        if page.status not in ("ok", "partial") or page.safe_code:
            continue
        try:
            url = public.egress.open(page.url, route=page.provenance)
        except Unsafe:
            continue
        if search and not public.site.accepts(url):
            continue
        if denied_x and is_x(page.url):
            continue
        title, body = safe_text(page.title), safe_text(page.text)
        if share_review.screen(public.turn, public.run, title=title, text=body, url=url):
            return public.deny()
        title, body = excerpt(title, 160), clean(body, None)
        text = clip(body, 450 if search and not primary else ARTICLE_CHARS)
        if not visual and not page.links and not (search and title and page.channel == "searxng") and (not text or text == title) and not (
            public.fetch_media and (video and page.video or images and page.images)
        ):
            continue
        host = urlsplit(url).hostname
        if search:
            ref = register(public, url, title)
        incomplete = page.status == "partial" or len(text) < len(body)
        coverage = "snippet" if search and not primary else "excerpt" if incomplete else "article"
        item = {
            "ref": ref,
            "source": host,
            "title": title,
            "text": text,
            "coverage": coverage,
            "citation": _citation(url, getattr(public.turn.web, "sites", None)),
        }
        if page.meta:
            item["meta"] = safe_text(page.meta)
        items.append(item)
        if page.links and not search and (links := page_links(public, page)):
            items[-1]["links"] = links
        if page.truncated:
            items[-1]["truncated"] = True
        positions = page.image_ordinals or tuple(range(1, len(page.images) + 1))
        slots = page.image_slots or len(page.images)
        if public.fetch_media and images:
            # Preserve holes in native attachment lists, even when one image URL is missing.
            for index, url in zip(positions[:MAX_SHARE_IMAGES], page.images[:MAX_SHARE_IMAGES]):
                if denied_x and is_x(url):
                    continue
                pages[ref, offset + index] = page
                candidates.append((ref, offset + index, url))
            gaps.extend(
                {"ref": ref, "ordinal": offset + i, "safe_code": "media_unavailable"}
                for i in range(1, min(slots, MAX_SHARE_IMAGES) + 1)
                if i not in positions
            )
            offset += slots
            public.offsets[source_key] = offset
    if search and public.fetch_media:
        for url in native_images:
            if denied_x and is_x(url):
                continue
            if share_review.screen(public.turn, public.run, url=url):
                return public.deny()
            offset += 1
            pages["images", offset] = Page("ok", url)
            candidates.append(("images", offset, url))
        public.offsets[source_key] = offset
    code = "ok" if items else "empty_result" if search else "title_only"
    passages = public_passages.project(public, items, search=search)
    public.passages.update(passages)
    reply = {
        "safe_code": code,
        "items": items,
        "attempts": attempts or [diagnostics.attempt(pairs[0][1].channel, code)],
    }
    if items and cached is not None:
        if cached:
            reply.update(assets=cached, asset_ids=[a["asset_id"] for a in cached])
        return reply
    online_clip = bool(video and not pairs[0][1].video and web_clips.online_enabled())
    if (items or candidates or online_clip or live_clips) and public.include_media:
        done_live = set()
        if live_clips:
            done_live = public.media.gather_clips(*pairs[0], reply, max(0, end - time.monotonic()))
            if done_live:
                candidates = [(r, o, u) for r, o, u in candidates if o not in done_live]
                reply["safe_code"] = "ok"
        if images and (not video or candidates) and (candidates or not done_live):
            public.media.gather(candidates, reply, public.timeout, search=search, pages=pages)
            if gaps:
                reply["gaps"] = (gaps + reply.get("gaps", []))[:MAX_SHARE_IMAGES]
            if reply.get("assets"):
                reply["safe_code"] = "ok"
            if search and public.fetch_media and (reply.get("gaps") or len(reply.get("assets", ())) < public.media.limit):
                reply["hint"] = "图不够可按来源编号进结果页取图或换词补搜，实在不够就先发找到的部分。"
        if video:
            public.media.gather_clip(*pairs[0], reply, max(0, end - time.monotonic()), inspect=public.inspect_clip)
            if reply.get("assets") or reply.get("preview"):
                reply["safe_code"] = "ok"
        if done_live and reply.get("assets"):
            reply["assets"].sort(key=lambda a: a.get("ordinal", 0))
            reply["asset_ids"] = [a["asset_id"] for a in reply["assets"]]
    return reply


def article(public, ref, url, row, page):
    code = page.safe_code or {
        "restricted": "access_wall",
        "login_required": "access_wall",
        "unreadable": "empty_result",
    }.get(page.status, "ok")
    if code == "empty_result" and public.access.clip and web_clips.online_enabled():
        from dataclasses import replace

        page, code = replace(page, status="partial", safe_code=""), "ok"
    if code != "ok":
        result = {
            "safe_code": diagnostics.code(code),
            "status": page.status,
            "attempts": [diagnostics.attempt(page.channel, code)],
        }
        if code == "unsupported_content_type":
            result["url"] = redact(url)
            if page.text:
                result["detail"] = page.text
            result["hint"] = (
                f"该链接指向文件下载直链（{page.text or '非网页内容'}），不是网页。"
                "如链接路径可对应到同站点的项目主页或发布页，可直接用 web_fetch 读取对应公开页面来介绍它；"
                "否则如实说明这是下载直链，不要说打不开或让用户截图。"
            )
        if code in ("access_wall", "login_required") and ref.startswith("link") and row.get("description"):
            card = {
                "ref": ref,
                "source": urlsplit(url).hostname,
                "coverage": "card",
                "title": excerpt(safe_text(row["title"]), 160),
                "text": excerpt(safe_text(row["description"]), 500),
            }
            if share_review.screen(public.turn, public.run, title=card["title"], text=card["text"]):
                return public.deny()
            result["items"] = [card]
        return result
    reply = collect(public, [(ref, page)], [], search=False)
    if page.truncated and reply.get("items"):
        reply.update(status="partial", truncated=True)
    return reply


def search_results(public, first, query, args, end):
    """Only supplement an authorized image search that still has room after decoding."""
    reply = routed(public, *first)
    other = getattr(public.routes.ports, "tavily", None)
    if (first[0] != "searxng" or not other or not public.fetch_media or public.blocked
            or not public.media.can_refill() or (left := end - time.monotonic()) < 1):
        return reply
    extra = public.routes.search_port(other, query, args, left, media=True)
    public.timeout = max(0, end - time.monotonic())
    more = routed(public, *extra)
    if public.blocked:
        return more
    for key in ("items", "assets", "asset_ids", "attempts", "gaps"):
        if more.get(key):
            reply.setdefault(key, []).extend(more[key])
    if more["safe_code"] == "ok" or reply["safe_code"] != "ok":
        reply["safe_code"] = more["safe_code"]
    if len(reply.get("assets", ())) >= public.media.search_limit:
        reply.pop("hint", None)
    elif more.get("hint"):
        reply["hint"] = more["hint"]
    return reply


def routed(public, provider, value, cursor, *, ref=""):
    attempts = [diagnostics.attempt(provider, value.code)]
    if not (value.pages or value.images):
        return {
            "safe_code": diagnostics.code(value.code),
            "attempts": attempts,
            "retry_ms": value.retry_ms,
        }
    pages = value.pages
    if value.primary:
        # Timeline pages can overlap. Keep a stable per-run identity even across a retry or restart.
        pages = []
        for p in value.pages:
            identity = digest(provider, ref, public.egress.open(p.url), public.fetch_media)
            if identity not in public.seen_items:
                public.seen_items.add(identity)
                pages.append(p)
        if not pages:
            reply = {"safe_code": "empty_result", "attempts": attempts}
            if cursor:
                reply["cursor"] = cursor
            return reply
    reply = collect(public, [(ref, p) for p in pages], attempts, search=not ref, primary=value.primary,
                    native_images=value.images)
    if cursor and reply["safe_code"] == "ok":
        reply["cursor"] = cursor
    return reply
