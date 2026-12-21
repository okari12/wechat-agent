"""Public text and search port. No model, memory, account profile or persistent cookie jar."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field, replace
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

from . import public_browser
from .contracts import MAX_SHARE_IMAGES
from .diagnostics import attempt, transport
from .excerpts import article
from .public_http import (
    PublicHTTP,
    Unsafe,
    login_url,
    public_url,
    redact,
    remaining,
    target,
)
from .sites import Registry
from .sites.content import content_rule
from .sites.requests import MediaScope, Request
from .sites.search import endpoints, search_rows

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
    media_scope: MediaScope | None = field(default=None, repr=False, compare=False)
    provenance: Request | None = field(default=None, repr=False, compare=False)

    def media_request(self, url):
        return self.media_scope.request(self.url, url) if self.media_scope else None

    def without_secrets(self, fields):
        title, text = self.title, self.text
        links = (self.video, *self.video_candidates, *self.images)
        for value in sorted(fields, key=len, reverse=True):
            title, text = title.replace(value, "[已隐藏]"), text.replace(value, "[已隐藏]")
        page = replace(self, title=title, text=text)
        if any(value in url for url in links for value in fields):
            return replace(page, video="", images=(), video_candidates=(), media_scope=None)
        return page


def compact(value, size):
    return " ".join(value.split())[:size]


class _Article(HTMLParser):
    def __init__(self, article_id=""):
        super().__init__()
        self.article_id = article_id
        self.container = ""
        self.ignored = []
        self.title = []
        self.article = []
        self.body = []
        self.description = ""
        self.meta_title = ""
        self.heading = self.login_form = False
        self.depth = 0
        self.in_video = False
        self.clips, self.pictures = [], []

    def handle_starttag(self, tag, attrs):
        # Semantic footers within an article can contain corrections and eligibility conditions.
        if tag in ("script", "style", "nav", "noscript", "svg", "template", "iframe") or (tag == "footer" and not self.depth):
            self.ignored.append(tag)
        if self.ignored:
            return
        if tag == "title":
            self.heading = True
        fields = dict(attrs)
        if tag == "input" and (fields.get("type") or "").casefold() == "password":
            self.login_form = True
        if tag == "form" and "login" in (fields.get("action") or "").casefold():
            self.login_form = True
        if self.article_id:
            if not self.depth and fields.get("id") == self.article_id:
                self.container = tag
            if tag == self.container:
                self.depth += 1
        elif tag in ("article", "main"):
            self.depth += 1
        if tag == "video":
            self.in_video = True
        if tag in ("source", "video") and self.in_video and len(self.clips) < 8:
            self.clips.append(fields.get("src"))
        if tag == "img" and self.depth and len(self.pictures) < 16:
            lazy = fields.get("data-src") if self.article_id else None
            self.pictures.append(lazy or fields.get("src"))
        if tag == "meta":
            name = (fields.get("property") or fields.get("name") or "").lower()
            value = fields.get("content") or ""
            if name in ("og:video", "og:video:url", "og:video:secure_url", "twitter:player:stream") and len(self.clips) < 8:
                self.clips.append(value)
            if name in ("og:image", "og:image:url", "twitter:image") and len(self.pictures) < 16:
                self.pictures.append(value)
            if name == "og:title":
                self.meta_title = value
            if name in ("description", "og:description"):
                self.description = value

    def handle_endtag(self, tag):
        if self.ignored:
            if tag == self.ignored[-1]:
                self.ignored.pop()
            return
        if tag == "video":
            self.in_video = False
        if tag == "title":
            self.heading = False
        if (tag == self.container if self.article_id else tag in ("article", "main")):
            self.depth = max(0, self.depth - 1)
            if not self.depth:
                self.container = ""

    def handle_data(self, value):
        if self.ignored:
            return
        if self.heading:
            self.title.append(value)
        else:
            self.body.append(value)
            if self.depth:
                self.article.append(value)


def _assets(url, links):
    candidates = []
    for link in links:
        if not link or len(link) > 2048:
            continue
        try:
            resolved = public_url(urljoin(url, link))
        except ValueError:
            continue
        if resolved != url and resolved not in candidates:
            candidates.append(resolved)
    return candidates


def _resolve(url, status, kind, raw):
    rule = content_rule(url)
    if rule.blocked:
        return Page("restricted", redact(url))
    if status == 401 or login_url(url):
        return Page("login_required", redact(url))
    if status in (403, 429):
        return Page("restricted", url)
    if status != 200:
        return Page("unreadable", url)
    if kind == "video/mp4":
        return Page("partial", url, channel="video", video=url)
    title, description, assets = "", "", {}
    if kind == "text/plain":
        structured = False
        text, shortened = article(raw)
        if rule.article_id:
            return Page("restricted", redact(url))
    else:
        data = _Article(rule.article_id)
        data.feed(raw)
        data.close()
        if data.login_form:
            return Page("login_required", url)
        assets = {"video": "" if rule.article_id else next(iter(_assets(url, data.clips)), ""),
                  "images": tuple(_assets(url, data.pictures)[:MAX_SHARE_IMAGES if rule.article_id else 4])}
        title = compact(" ".join(data.title) or data.meta_title, 180)
        description = compact(data.description, 500)
        structured = bool(data.article)
        text, shortened = article(" ".join(data.article or data.body))
        if rule.article_id and (not structured or not text or rule.is_wall(text)):
            return Page("restricted", redact(url))
    # Only ambiguous subject words get the benefit of substantial visible prose.
    # Challenge widgets, verification prompts and gate-specific titles always win.
    substantial = len(text) >= (120 if structured else 400)
    if (_GATE_TITLE.fullmatch(title) or public_browser.challenge(raw, article=substantial)
            or public_browser.challenge(title + "\n" + text, article=substantial)
            or rule.is_interstitial(title, text)):
        return Page("restricted", redact(url))
    if _LIMITED.search(title) or (len(text) < 400 and _LIMITED.search(text)):
        return Page("login_required", url)
    if rule.article_id:
        return Page("ok" if len(text) >= 32 and not shortened else "partial", url, title, text, **assets)
    if len(text) < 32:
        if not (description or title or text or assets.get("video") or assets.get("images")):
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
        self.cache_identity = ("article-5", sites.version, allow_browser, allow_media)
        self.allow_media = allow_media
        self.http = PublicHTTP(transport=transport, resolve=resolve, referer=sites.referer)
        self.render = render
        self.allow_browser, self.allow_search = allow_browser, allow_search

    def for_task(self, boundary):
        """Carry the per-run disclosure policy into redirects and media I/O without mutating a shared port."""
        from copy import copy

        bound = copy(self)
        bound.http = copy(self.http)
        bound.http.destination = boundary.open
        return bound

    def _inspect_document(self, url, mime, raw):
        site = self.sites.find(urlsplit(url).hostname)
        if site and site.login:
            raise public_browser.Stop("login_required")
        page = _resolve(url, 200, mime, raw)
        if page.status in ("restricted", "login_required"):
            raise public_browser.Stop("blocked" if page.status == "restricted" else page.status)

    def browse(self, url, *, screenshot=False, scroll=0, timeout_s=15, guard=lambda: None, continuation=False):
        from copy import copy

        if not self.allow_browser or screenshot and not self.allow_media:
            return public_browser.Rendered("service_unavailable")
        http = copy(self.http)
        http.referer = None
        return public_browser.render(http, url, inspect=self._inspect_document, guard=guard,
                                     screenshot=screenshot, scroll=scroll, timeout_s=timeout_s, continuation=continuation)

    def read_scoped(self, url, *, host, timeout_s):
        """Exact-host supplementary text, including redirects. No browser, CDN or site API expansion."""
        try:
            return self.read(url, browser=False, media=False, timeout_s=timeout_s, host_only=host)
        except Unsafe:
            return Page("unreadable", url, safe_code="search_scope_unavailable")

    def read(self, url, *, browser=False, media=None, timeout_s=15.0, host_only="", guard=lambda: None, route=None):
        end = time.monotonic() + min(timeout_s, 20)
        initial = self.target(url)
        route = route or self.sites.request(initial)
        private = set()
        status = 0
        try:
            options = {"host_only": host_only} if host_only else {}
            if route:
                options.update(route=route, private=private)
            address, status, kind, raw = self.http.get(initial, end=end, **options)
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
            if status == 200 and not host_only:
                page = self.sites.enrich(page, raw, self.http, end, self.allow_media and media in (None, True))
                if page.status == "login_required":
                    return Page("login_required", self.redact(address), safe_code="login_required")
            if private:
                page = page.without_secrets(private)
        except Unsafe:
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise TimeoutError() from None
        except (OSError, httpx.TransportError):
            page = Page("unreadable", self.redact(initial), safe_code="connection_error")
        except (ValueError, httpx.HTTPError, httpx.InvalidURL):
            page = Page("unreadable", self.redact(initial))
        if (status == 200 and not host_only and browser and self.allow_browser and page.status in ("partial", "unreadable")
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
                _, status, _, raw = self.http.get(link, end=deadline)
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
