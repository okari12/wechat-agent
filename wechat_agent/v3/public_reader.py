"""Public text and search port. No model, memory, account profile or persistent cookie jar."""
from __future__ import annotations

from dataclasses import dataclass
from html.parser import HTMLParser
import re
import time
from urllib.parse import urljoin, urlsplit

import httpx

from .public_http import PublicHTTP, Unsafe as Unsafe, public_url as public_url, remaining
from .public_http import redact as redact, target as target
from .sites import Registry
from .sites.search import endpoints, search_rows

_LIMITED = re.compile(r"请.{0,5}(?:登录|登陆)|(?:登录|登陆)(?:后|即可|查看更多)|需要登录|"
                      r"(?:log|sign) in (?:to|for)|login required|^登录$", re.I)
_BLOCKED = re.compile(r"安全验证|访问异常|人机验证|请完成验证|访问过于频繁|captcha|verify you are human|access denied", re.I)


@dataclass(frozen=True)
class Page:
    status: str
    url: str
    title: str = ""
    text: str = ""
    channel: str = "http"
    video: str = ""
    images: tuple[str, ...] = ()
    duration: float = 0
    video_bytes: int = 0


def compact(value, size):
    return " ".join(value.split())[:size]


class _Article(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ignored = []
        self.title = []
        self.article = []
        self.body = []
        self.description = ""
        self.meta_title = ""
        self.heading = False
        self.depth = 0
        self.in_video = False
        self.clips, self.pictures = [], []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "nav", "footer", "noscript", "svg", "template", "iframe"):
            self.ignored.append(tag)
        if self.ignored:
            return
        if tag == "title":
            self.heading = True
        if tag in ("article", "main"):
            self.depth += 1
        fields = dict(attrs)
        if tag == "video":
            self.in_video = True
        if tag in ("source", "video") and self.in_video and len(self.clips) < 8:
            self.clips.append(fields.get("src"))
        if tag == "img" and self.depth and len(self.pictures) < 16:
            self.pictures.append(fields.get("src"))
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
        if tag in ("article", "main"):
            self.depth = max(0, self.depth - 1)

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
    if status == 401:
        return Page("login_required", url)
    if status in (403, 429):
        return Page("restricted", url)
    if status != 200:
        return Page("unreadable", url)
    if kind == "video/mp4":
        return Page("partial", url, channel="video", video=url)
    title, description, assets = "", "", {}
    if kind == "text/plain":
        text = compact(raw, 6000)
    else:
        data = _Article()
        data.feed(raw)
        data.close()
        assets = {"video": next(iter(_assets(url, data.clips)), ""),
                  "images": tuple(_assets(url, data.pictures)[:4])}
        title = compact(" ".join(data.title) or data.meta_title, 180)
        description = compact(data.description, 500)
        text = compact(" ".join(data.article or data.body), 6000)
    if _LIMITED.search(title) or (len(text) < 400 and _LIMITED.search(text)):
        return Page("login_required", url)
    if _BLOCKED.search(title) or (len(text) < 400 and _BLOCKED.search(text)):
        return Page("restricted", url)
    if len(text) < 32:
        if not (description or title or text or assets.get("video") or assets.get("images")):
            return Page("unreadable", url)
        return Page("partial", url, title, description or text, **assets)
    return Page("ok", url, title, text, **assets)


class PublicReader:
    def __init__(self, *, transport=None, resolve=None, render=None, sites=Registry(),
                 allow_browser=True, allow_search=True, allow_media=False):
        self.sites = sites
        self.durations = sites.durations
        self.target, self.redact, self.duration = sites.target, sites.redact, sites.duration
        self.cache_identity = (sites.version, allow_browser, allow_media)
        self.allow_media = allow_media
        self.http = PublicHTTP(transport=transport, resolve=resolve, referer=sites.referer)
        self.render = render or sites.render
        self.allow_browser, self.allow_search = allow_browser, allow_search

    def read(self, url, *, browser=False, media=None, timeout_s=15.0):
        end = time.monotonic() + min(timeout_s, 20)
        initial = self.target(url)
        try:
            address, status, kind, raw = self.http.get(initial, end=end)
            site = self.sites.find(urlsplit(address).hostname)
            if site and site.login:
                return Page("login_required", address)
            page = _resolve(address, status, kind, raw)
            if status == 200:
                page = self.sites.enrich(page, raw, self.http, end, self.allow_media and media in (None, True))
        except Unsafe:
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise TimeoutError() from None
        except (ValueError, OSError, httpx.HTTPError, httpx.InvalidURL):
            page = Page("unreadable", initial)
        if (browser and self.allow_browser and page.status in ("partial", "unreadable")
                and (known := self.sites.browser(page.url))):
            left = end - time.monotonic()
            if left > 1:
                try:
                    text = self.render(known, timeout=left)
                except (ValueError, OSError, RuntimeError):
                    text = ""
                if text:
                    loaded = _resolve(known, 200, "text/plain", text)
                    if loaded.status != "unreadable":
                        return Page(loaded.status, known, text=loaded.text, channel="browser",
                                    video=page.video, images=page.images)
        return page

    def download(self, url, file, *, kind, max_bytes, timeout_s):
        if not self.allow_media:
            raise Unsafe("media_disabled")
        try:
            return self.http.download(url, file, end=time.monotonic()+min(timeout_s, 60),
                                      kind=kind, limit=max_bytes)
        except httpx.TimeoutException:
            raise TimeoutError() from None
        except (httpx.HTTPError, httpx.InvalidURL):
            raise OSError("media_unreadable") from None

    def search(self, query, *, timeout_s=12.0):
        if not self.allow_search:
            return []
        end = time.monotonic() + min(15, timeout_s)
        channels = tuple(endpoints(query))
        for i, (channel, link) in enumerate(channels):
            left = len(channels) - i
            now = time.monotonic()
            if now >= end:
                break
            # Leave time for an independent channel without broadcasting a query in parallel.
            deadline = end if left == 1 else now + min(3.0, (end - now) / left)
            try:
                _, status, _, raw = self.http.get(link, end=deadline)
                if status != 200:
                    continue
                hits = []
                for row in search_rows(channel, raw):
                    if not row["title"] or not row["description"]:
                        continue
                    try:
                        url = self.target(row["link"])
                        self.http.pin(url, deadline)
                    except (ValueError, OSError):
                        continue
                    if not any(hit.url == url for hit in hits):
                        hits.append(Page("ok", url, compact(row["title"], 160),
                                         compact(row["description"], 500), channel))
                    if len(hits) >= 5:
                        break
                if hits:
                    return hits
                remaining(end)
            except (OSError, httpx.HTTPError, httpx.InvalidURL, ValueError):
                continue
        return []
