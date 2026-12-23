"""Public text and search port. No model, memory, account profile or persistent cookie jar."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field, replace
from urllib.parse import urlsplit

import httpx

from ..activity.diagnostics import attempt, transport
from ..context.excerpts import article
from ..contracts import MAX_SHARE_IMAGES, MAX_VIDEO_CANDIDATES, Rejected
from ..sites import Registry
from ..sites.content import challenge_url, content_rule
from ..sites.requests import MediaScope, Request
from ..sites.search import endpoints, search_rows
from . import browser as public_browser
from . import clips
from .http import (
    Document,
    PublicHTTP,
    Unsafe,
    login_url,
    public_url,
    redact,
    remaining,
    target,
)
from .markup import _Article, _assets, _links, compact

__all__ = ["Page", "PublicReader", "Unsafe", "public_url", "redact", "target"]
_DEFAULT_SITES = Registry()

_LIMITED = re.compile(r"请.{0,5}(?:登录|登陆)|(?:登录|登陆)(?:后|即可|查看更多)|需要登录|"
                      r"(?:log|sign) in (?:to|for)|login required|^登录$", re.IGNORECASE)
_GATE_TITLE = re.compile(r"(?:(?:微信|公众号|系统)\s*[-|：:]?\s*)?(?:安全验证|访问异常)(?:\s*[-|：:]\s*微信.*)?")


@dataclass(frozen=True)
class Page:
    status: str
    url: str
    title: str = ""
    text: str = ""
    channel: str = "http"
    video: str = field(default="", repr=False)
    images: tuple[str, ...] = field(default=(), repr=False)
    duration: float = 0
    video_bytes: int = 0
    safe_code: str = ""
    image_ordinals: tuple[int, ...] = ()
    image_slots: int = 0
    video_candidates: tuple[str, ...] = field(default=(), repr=False)
    videos: tuple[tuple[int, tuple[str, ...]], ...] = field(default=(), repr=False)
    media_scope: MediaScope | None = field(default=None, repr=False, compare=False)
    provenance: Request | None = field(default=None, repr=False, compare=False)
    truncated: bool = False
    video_gap: str = ""
    meta: str = ""
    links: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    def media_request(self, url):
        return self.media_scope.request(self.url, url) if self.media_scope else None

    def without_secrets(self, fields):
        title, text, meta = self.title, self.text, self.meta
        links = (self.video, *self.video_candidates, *self.images, *(u for _, cs in self.videos for u in cs))
        for value in sorted(fields, key=len, reverse=True):
            title = title.replace(value, "[已隐藏]")
            text = text.replace(value, "[已隐藏]")
            meta = meta.replace(value, "[已隐藏]")
        scope = replace(self.media_scope, private=frozenset(fields)) if self.media_scope else None
        safe = tuple((label, url) for label, url in self.links if not any(v in label or v in url for v in fields))
        page = replace(self, title=title, text=text, meta=meta, media_scope=scope, links=safe)
        if any(value in url for url in links for value in fields):
            return replace(page, video="", images=(), video_candidates=(), videos=(), media_scope=None)
        return page


def _resolve(url, status, kind, raw):
    rule = content_rule(url)
    if challenge_url(url):
        return Page("restricted", redact(url))
    if status == 401 or login_url(url):
        return Page("login_required", redact(url))
    if status in (403, 429):
        return Page("restricted", url)
    if status == 415:
        info = f"MIME: {kind}" if kind else "非网页文件"
        if raw and raw.isascii() and raw.isdecimal():
            mb = int(raw) / (1024 * 1024)
            info += f"，大小约 {mb:.1f} MB" if mb >= 1 else f"，大小 {int(raw)} 字节"
        return Page("unreadable", redact(url), text=info, safe_code="unsupported_content_type")
    if status != 200:
        return Page("unreadable", url)
    if kind == "video/mp4":
        return Page("partial", url, channel="video", video=url)
    title, description, assets = "", "", {}
    login_form, banner = False, ""
    if kind == "text/plain":
        structured = False
        text, shortened = article(raw)
        if rule.article_id:
            return Page("restricted", redact(url))
    else:
        data = _Article(rule.article_id)
        data.feed(raw)
        data.close()
        if data.widget:
            return Page("restricted", redact(url))
        login_form, banner = data.login_form, data.banner.casefold()
        clips = () if rule.article_id else tuple(_assets(url, data.clips)[:MAX_VIDEO_CANDIDATES])
        assets = {"video": clips[0] if clips else "", "video_candidates": clips, "links": _links(url, data.links + data.nav_links),
                  "images": tuple(_assets(url, data.pictures)[:MAX_SHARE_IMAGES if rule.article_id else 4])}
        title = compact(" ".join(data.title) or data.meta_title, 180)
        description = compact(data.description, 500)
        structured = bool(data.article)
        text, shortened = article(" ".join(data.article or data.body))
        if rule.article_id and (not structured or not text or rule.is_wall(text)):
            return Page("restricted", redact(url))
    # Only the visible interstitial, never scripts, URLs in markup or article subject matter.
    short = len(text) < (32 if structured else 400)
    visible = (title + " " + text).strip().casefold()
    gate = ("请先完成安全验证", "请完成验证", "请完成人机验证", "环境异常，请去验证",
            "verify you are human", "checking your browser")
    if (_GATE_TITLE.fullmatch(title) or banner.startswith(gate) or text.casefold().startswith(gate)
            or rule.is_interstitial(title, text)
            or short and any(marker in visible for marker in gate + (
                "安全验证", "访问异常", "人机验证", "点击验证", "去验证", "访问过于频繁", "access denied",
                "captcha", "cloudflare turnstile", "cf-turnstile", "data-sitekey"))):
        return Page("restricted", redact(url))
    if (short and (login_form or _LIMITED.search(visible))) or _LIMITED.match(text):
        return Page("login_required", redact(url))
    if rule.article_id:
        return Page("ok" if len(text) >= 32 and not shortened else "partial", url, title, text, **assets)
    if len(text) < 32:
        if not (description or title or text or assets.get("video") or assets.get("images") or assets.get("links")):
            return Page("unreadable", url)
        return Page("partial", url, title, description or text, **assets)
    return Page("partial" if shortened else "ok", url, title, text, **assets)


class PublicReader:
    def __init__(self, *, transport=None, resolve=None, render=None, sites=_DEFAULT_SITES,
                 allow_browser=True, allow_search=True, allow_media=False, ports=None, allow_recovery=False):
        self.ports = ports
        self.allow_recovery = allow_recovery
        self.sites = sites
        self.durations = sites.durations
        self.target, self.redact, self.duration = sites.fetch_url, sites.citation_url, sites.duration
        self.cache_identity = ("article-8", sites.version, allow_browser, allow_media)
        if local := getattr(ports, "amagi", None):
            self.cache_identity += (local.identity,)
        self.allow_media = allow_media
        self.http = PublicHTTP(transport=transport, resolve=resolve, referer=sites.referer)
        self.render = render
        self.allow_browser, self.allow_search = allow_browser, allow_search

    observe = None

    def for_task(self, boundary, *, observe=None):
        """Carry the per-run disclosure policy into redirects and media I/O without mutating a shared port."""
        from copy import copy

        bound = copy(self)
        bound.http = copy(self.http)
        bound.http.destination = boundary.open
        bound.observe = observe
        return bound

    def _document(self, url, *, provider="http", **options):
        start = time.monotonic()
        try:
            doc = Document(*self.http.get(url, **options))
        except (OSError, ValueError, httpx.HTTPError, httpx.InvalidURL) as exc:
            if self.observe:
                error = "timeout" if isinstance(exc, (TimeoutError, httpx.TimeoutException)) else "request_failed"
                self.observe("" if isinstance(exc, (Unsafe, Rejected)) else url, provider, start, error=error)
            raise
        if self.observe:
            self.observe(doc.url, provider, start, status=doc.status)
        return doc

    def with_videos(self, page, candidates):
        """DOM and optional parser hints have no detector-granted network privileges."""
        if not self.allow_media or self.sites.find(urlsplit(page.url).hostname) or page.truncated:
            return page
        urls = []
        for link in _assets(page.url, candidates):
            try:
                address = self.http.destination(link)
            except Unsafe:
                continue
            if not (challenge_url(address) or login_url(address)) and address not in urls:
                urls.append(address)
            if len(urls) >= MAX_VIDEO_CANDIDATES:
                break
        if not urls:
            return page
        return replace(page, status="partial" if page.status == "unreadable" else page.status,
                       video=urls[0], video_candidates=tuple(urls))

    def _inspect_document(self, url, mime, raw):
        site = self.sites.find(urlsplit(url).hostname)
        if site and site.login:
            raise public_browser.Stop("login_required")
        page = _resolve(url, 200, mime, raw)
        if page.status in ("restricted", "login_required"):
            raise public_browser.Stop("blocked" if page.status == "restricted" else page.status)

    def browse(self, url, *, screenshot=False, scroll=0, timeout_s=15, guard=lambda: None, continuation=False, steps=()):
        from copy import copy

        if not self.allow_browser or screenshot and not self.allow_media:
            return public_browser.Rendered("service_unavailable")
        http = copy(self.http)
        http.referer = None
        return public_browser.render(http, url, inspect=self._inspect_document, guard=guard,
                                     screenshot=screenshot, scroll=scroll, timeout_s=timeout_s, continuation=continuation, steps=steps)

    def read_scoped(self, url, *, host, timeout_s):
        """Exact-host supplementary text, including redirects. No browser, CDN or site API expansion."""
        try:
            return self.read(url, browser=False, media=False, timeout_s=timeout_s, host_only=host)
        except Unsafe:
            return Page("unreadable", url, safe_code="search_scope_unavailable")

    def read(self, url, *, browser=False, media=None, timeout_s=15.0, host_only="", guard=lambda: None, route=None, video=False):
        end = time.monotonic() + min(timeout_s, 20)
        initial = self.target(url)
        route = route or self.sites.request(initial)
        private = set()
        status, truncated = 0, False
        try:
            options = {"host_only": host_only} if host_only else {}
            if route:
                options.update(route=route, private=private)
            address, status, kind, raw, truncated = self._document(initial, end=end, **options)
            if content_rule(address).blocked:
                return Page("restricted", redact(address), safe_code="access_wall")
            site = self.sites.find(urlsplit(address).hostname)
            if site and site.login:
                return Page("login_required", redact(address), safe_code="login_required")
            if route and route.profile.share_parameters:
                address = self.redact(address)
            page = _resolve(address, status, kind, raw)
            if page.status == "login_required":
                return replace(page, safe_code="login_required")
            if status != 200:
                page = replace(page, safe_code=transport(status))
            if truncated:
                # Never recover media, script state, metadata or browser results from a cut document.
                if page.status in ("ok", "partial"):
                    page = Page("partial", self.redact(address), page.title, page.text, truncated=True)
            elif status == 200 and not host_only:
                page = self.sites.enrich(page, raw, self.http, end, self.allow_media and media in (None, True))
                local = getattr(self.ports, "amagi", None)
                if (video and self.allow_media and media and not site and not private
                        and not (local and local.identify(address))
                        and kind in ("text/html", "application/xhtml+xml")):
                    page = clips.discover(self, page, raw, end, browser=browser, guard=guard)
                if page.status == "login_required":
                    return Page("login_required", self.redact(address), safe_code="login_required")
            if private:
                page = page.without_secrets(private)
        except (Unsafe, Rejected):
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise TimeoutError() from None
        except (OSError, httpx.TransportError):
            page = Page("unreadable", self.redact(initial), safe_code="connection_error")
        except (ValueError, httpx.HTTPError, httpx.InvalidURL):
            page = Page("unreadable", self.redact(initial))
        if (status == 200 and not truncated and not host_only and browser and self.allow_browser and page.status in ("partial", "unreadable")
                and (known := self.sites.browser(page.url))):
            left = end - time.monotonic()
            if left > 1:
                try:
                    if self.render:
                        text = self.render(known, timeout=left)
                    else:
                        view = self.browse(known, timeout_s=left, guard=guard)
                        if view.status in ("blocked", "login_required", "policy_denied"):
                            state = "login_required" if view.status == "login_required" else "restricted"
                            return Page(state, known, channel="browser",
                                        safe_code="login_required" if state == "login_required" else "access_wall")
                        if view.status != "ok":
                            return page
                        known, text = view.url, view.text
                except (ValueError, OSError, RuntimeError):
                    text = ""
                if text:
                    loaded = _resolve(known, 200, "text/plain", text)
                    if loaded.status != "unreadable":
                        return replace(page, status=loaded.status, url=known, title="", text=loaded.text, channel="browser")
        if route and route.origin == "user_shared":
            page = replace(page, provenance=replace(route, initial=page.url))
        return page

    def download(self, url, file, *, kind, max_bytes, timeout_s, route=None):
        if not self.allow_media:
            raise Unsafe("media_disabled")
        try:
            return self.http.download(url, file, end=time.monotonic()+min(timeout_s, 60),
                                      kind=kind, limit=max_bytes, route=route)
        except httpx.TimeoutException:
            raise TimeoutError() from None
        except (httpx.HTTPError, httpx.InvalidURL):
            raise OSError("media_unreadable") from None

    def search(self, query, *, timeout_s=12.0):
        return self.search_with_attempts(query, timeout_s=timeout_s)[0]

    def search_with_attempts(self, query, *, timeout_s=12.0):
        attempts = []
        if not self.allow_search:
            return [], [attempt("search", "feature_disabled")]
        end = time.monotonic() + min(15, timeout_s)
        channels = tuple(endpoints(query))
        for i, (channel, link) in enumerate(channels):
            left = len(channels) - i
            now = time.monotonic()
            if now >= end:
                attempts.append(attempt(channel, "read_timeout"))
                break
            # Leave time for an independent channel without broadcasting a query in parallel.
            deadline = end if left == 1 else now + min(3.0, (end - now) / left)
            try:
                _, status, _, raw, truncated = self._document(link, provider=channel, end=deadline)
                if truncated:
                    status = 413
                if status != 200:
                    attempts.append(attempt(channel, transport(status)))
                    continue
                hits = []
                for row in search_rows(channel, raw):
                    if not row["title"] or not row["description"]:
                        continue
                    try:
                        url = self.http.destination(self.target(row["link"]))
                        self.http.pin(url, deadline)
                    except (ValueError, OSError):
                        continue
                    if not any(hit.url == url for hit in hits):
                        hits.append(Page("ok", url, compact(row["title"], 160),
                                         compact(row["description"], 500), channel))
                    if len(hits) >= 5:
                        break
                if hits:
                    return hits, [*attempts, attempt(channel, "ok")]
                remaining(end)
                attempts.append(attempt(channel, "empty_result"))
            except (TimeoutError, httpx.TimeoutException):
                attempts.append(attempt(channel, "read_timeout"))
            except (OSError, httpx.TransportError):
                attempts.append(attempt(channel, "connection_error"))
            except (httpx.HTTPError, httpx.InvalidURL, ValueError):
                attempts.append(attempt(channel, "service_unavailable"))
        return [], attempts
