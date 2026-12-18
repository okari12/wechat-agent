"""Public text and search port. No model, memory, account profile or persistent cookie jar."""
from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from html.parser import HTMLParser
import re
import time
from urllib.parse import parse_qs, urlencode, urlsplit
from xml.etree import ElementTree

import httpx

from wechat_agent.tools.public_share import public_target, render_public_share
from .public_http import PublicHTTP, Unsafe as Unsafe, public_url as public_url, redact as redact, remaining, target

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

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "nav", "footer", "noscript", "svg", "template", "iframe"):
            self.ignored.append(tag)
        if self.ignored:
            return
        if tag == "title":
            self.heading = True
        if tag in ("article", "main"):
            self.depth += 1
        if tag == "meta":
            fields = dict(attrs)
            name = (fields.get("property") or fields.get("name") or "").lower()
            value = fields.get("content") or ""
            if name == "og:title":
                self.meta_title = value
            if name in ("description", "og:description"):
                self.description = value

    def handle_endtag(self, tag):
        if self.ignored:
            if tag == self.ignored[-1]:
                self.ignored.pop()
            return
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


def _resolve(url, status, kind, raw):
    if status == 401 or urlsplit(url).hostname == "passport.weibo.com":
        return Page("login_required", url)
    if status in (403, 429):
        return Page("restricted", url)
    if status != 200:
        return Page("unreadable", url)
    title, description = "", ""
    if kind == "text/plain":
        text = compact(raw, 6000)
    else:
        data = _Article()
        data.feed(raw)
        data.close()
        title = compact(" ".join(data.title) or data.meta_title, 180)
        description = compact(data.description, 500)
        text = compact(" ".join(data.article or data.body), 6000)
    if _LIMITED.search(title) or (len(text) < 400 and _LIMITED.search(text)):
        return Page("login_required", url)
    if _BLOCKED.search(title) or (len(text) < 400 and _BLOCKED.search(text)):
        return Page("restricted", url)
    if len(text) < 32:
        if not (description or title or text):
            return Page("unreadable", url)
        return Page("partial", url, title, description or text)
    return Page("ok", url, title, text)


class _Results(HTMLParser):
    def __init__(self):
        super().__init__()
        self.found = []
        self.current = ""

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            fields = dict(attrs)
            styles = (fields.get("class") or "").split()
            if "result__a" in styles:
                href = fields.get("href") or ""
                if href.startswith(("//duckduckgo.com/l/", "https://duckduckgo.com/l/", "/l/")):
                    href = parse_qs(urlsplit(href).query).get("uddg", [""])[0]
                self.current = "title"
                self.found.append({"link": href, "title": "", "description": ""})
            elif self.found and "result__snippet" in styles:
                self.current = "description"

    def handle_endtag(self, tag):
        if tag == "a":
            self.current = ""

    def handle_data(self, text):
        if self.current:
            self.found[-1][self.current] += text[:500]


def search_rows(channel, raw):
    if channel == "duckduckgo":
        html = _Results()
        html.feed(raw)
        html.close()
        return html.found[:10]
    if "<!" in raw.replace("<![CDATA[", ""):
        return []
    root = ElementTree.fromstring(raw)
    return [{k: item.findtext(k, "") for k in ("title", "link", "description")}
            for item in root.findall("./channel/item")[:10]]


class PublicReader:
    def __init__(self, *, transport=None, resolve=None, render=None,
                 allow_browser=True, allow_search=True):
        self.http = PublicHTTP(transport=transport, resolve=resolve)
        self.render = render or partial(render_public_share, active_python=True)
        self.allow_browser, self.allow_search = allow_browser, allow_search

    def read(self, url, *, browser=False, timeout_s=15.0):
        end = time.monotonic() + min(timeout_s, 20)
        initial = target(url)
        try:
            page = _resolve(*self.http.get(initial, end=end))
        except Unsafe:
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise TimeoutError() from None
        except (ValueError, OSError, httpx.HTTPError, httpx.InvalidURL):
            page = Page("unreadable", initial)
        if browser and self.allow_browser and page.status in ("partial", "unreadable") and (known := public_target(page.url)):
            left = end - time.monotonic()
            if left > 1:
                try:
                    text = self.render(known, timeout=left)
                except (ValueError, OSError, RuntimeError):
                    text = ""
                if text:
                    loaded = _resolve(known, 200, "text/plain", text)
                    if loaded.status != "unreadable":
                        return Page(loaded.status, known, text=loaded.text, channel="browser")
        return page

    def search(self, query, *, timeout_s=12.0):
        if not self.allow_search:
            return []
        end = time.monotonic() + min(15, timeout_s)
        endpoints = (("duckduckgo", "https://html.duckduckgo.com/html/?" + urlencode({"q": query})),
                     ("bing", "https://www.bing.com/search?" + urlencode({"format": "rss", "q": query})))
        for channel, link in endpoints:
            try:
                _, status, _, raw = self.http.get(link, end=end)
                if status != 200:
                    continue
                hits = []
                for row in search_rows(channel, raw):
                    if not row["title"] or not row["description"]:
                        continue
                    try:
                        url = target(row["link"])
                        self.http.pin(url, end)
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
            except (OSError, httpx.HTTPError, httpx.InvalidURL, ValueError, ElementTree.ParseError):
                continue
        return []
