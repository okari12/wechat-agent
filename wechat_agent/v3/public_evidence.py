"""Project public pages to observations, preserving coverage, original positions and source identity."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from . import diagnostics, public_passages, share_review
from .contracts import MAX_SHARE_IMAGES, digest
from .egress import redact as safe_text
from .excerpts import ARTICLE_CHARS, clean, clip, excerpt
from .public_http import Unsafe, redact
from .sites.services import excludes_x, is_x


def explain(reply):
    code = reply["safe_code"]
    if not reply.get("items") and code in diagnostics.WHY and code not in ("ok", "policy_denied"):
        reply.setdefault("hint", diagnostics.WHY[code] + "。可换词或核对其他获准来源。仍无材料时按当前口吻简述缺口，不猜正文或宣称已送达。")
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


def collect(public, pairs, attempts, *, search, primary=False, visual=False):
    items, candidates, gaps, pages = [], [], [], {}
    if not search and public.auto_clip and len(pairs) == 1 and pairs[0][1].video:
        public.access.choose_clip()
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
        if not visual and (not text or text == title) and not (
            public.fetch_media and (page.video if public.access.clip else page.images)
        ):
            continue
        host = urlsplit(url).hostname
        if search:
            ref = _hit(public, url, title)
        incomplete = page.status == "partial" or len(text) < len(body)
        coverage = "snippet" if search and not primary else "excerpt" if incomplete else "article"
        items.append(
            {
                "ref": ref,
                "source": host,
                "title": title,
                "text": text,
                "coverage": coverage,
                "citation": _citation(url, getattr(public.turn.web, "sites", None)),
            }
        )
        positions = page.image_ordinals or tuple(range(1, len(page.images) + 1))
        slots = page.image_slots or len(page.images)
        if public.fetch_media and not public.access.clip:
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
    code = "ok" if items else "empty_result" if search else "title_only"
    passages = public_passages.project(public, items, search=search)
    if items and public.review_text and share_review.review(public.turn, public.run, items):
        return public.deny()
    public.passages.update(passages)
    if items and not public.review_text:
        share_review.mark(public.turn, public.run, "review", "text_review_disabled")
    reply = {
        "safe_code": code,
        "items": items,
        "attempts": attempts or [diagnostics.attempt(pairs[0][1].channel, code)],
    }
    # Search returns candidates. Budget and download a clip only after a specific fetch.
    if search and public.access.clip:
        return reply
    denial = public.access.clip_denial if public.access.clip else public.access.denial
    if items and public.include_media and denial:
        gap = {"safe_code": denial}
        if public.access.clip:
            gap["kind"] = "video"
        reply["gaps"] = [gap]
    elif public.include_media and items and public.access.clip:
        if not search and len(pairs) == 1:
            public.media.gather_clip(*pairs[0], reply, public.timeout)
        else:
            reply["gaps"] = [{"kind": "video", "safe_code": "media_unavailable"}]
    elif public.include_media and items:
        public.media.gather(candidates, reply, public.timeout, search=search, pages=pages)
        if gaps:
            reply["gaps"] = (gaps + reply.get("gaps", []))[:MAX_SHARE_IMAGES]
    return reply


def _hit(public, url, title):
    for ref, row in public.sources.items():
        if ref.startswith("hit") and row["url"] == url:
            return ref
    ref = f"hit{1 + sum(k.startswith('hit') for k in public.sources)}"
    public.sources[ref] = {"url": url, "title": title}
    return ref


def article(public, ref, url, row, page):
    code = page.safe_code or {
        "restricted": "access_wall",
        "login_required": "access_wall",
        "unreadable": "empty_result",
    }.get(page.status, "ok")
    if code != "ok":
        result = {
            "safe_code": diagnostics.code(code),
            "attempts": [diagnostics.attempt(page.channel, code)],
        }
        if code in ("access_wall", "login_required") and ref.startswith("link") and row.get("description"):
            card = {
                "ref": ref,
                "source": urlsplit(url).hostname,
                "coverage": "card",
                "title": excerpt(safe_text(row["title"]), 160),
                "text": excerpt(safe_text(row["description"]), 500),
            }
            if (
                share_review.screen(public.turn, public.run, title=card["title"], text=card["text"])
                or public.review_text
                and share_review.review(public.turn, public.run, [card])
            ):
                return public.deny()
            result["items"] = [card]
        return result
    return collect(public, [(ref, page)], [], search=False)


def routed(public, provider, value, cursor, *, ref=""):
    attempts = [diagnostics.attempt(provider, value.code)]
    if not value.pages:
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
    reply = collect(public, [(ref, p) for p in pages], attempts, search=not ref, primary=value.primary)
    if cursor and reply["safe_code"] == "ok":
        reply["cursor"] = cursor
    return reply
