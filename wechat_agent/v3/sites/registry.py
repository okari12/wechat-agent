"""Local public-reader adapters. No plugin loading from messages, files or import strings."""
from __future__ import annotations

from dataclasses import dataclass, replace
import math
import re
from typing import Callable
from urllib.parse import urlsplit

from ..excerpts import ARTICLE_CHARS
from ..public_http import Unsafe, public_url, redact, target


@dataclass(frozen=True)
class Adapter:
    hosts: tuple[str, ...]
    revision: int = 1
    extract: Callable | None = None
    browser_target: Callable | None = None
    render: Callable | None = None
    citation: Callable | None = None
    login: bool = False
    referer: str = ""
    api: str = ""
    duration: tuple[str, int] | None = None

    def __post_init__(self):
        if (not isinstance(self.hosts, tuple) or not self.hosts or type(self.revision) is not int
                or self.revision < 1 or bool(self.render) != bool(self.browser_target)):
            raise ValueError("invalid_adapter")
        if self.duration is not None and (
            not isinstance(self.duration, tuple) or len(self.duration) != 2
            or not isinstance(self.duration[0], str) or not re.fullmatch("[a-z][a-z0-9_]{0,31}", self.duration[0])
            or type(self.duration[1]) is not int or not 1 <= self.duration[1] <= 1800
        ):
            raise ValueError("invalid_duration")
        for host in self.hosts:
            name = host.removeprefix("*.")
            if public_url(f"https://{name}/") != f"https://{name}/" or urlsplit(f"https://{name}").hostname != name:
                raise ValueError("invalid_host")
        for origin in (self.api, self.referer):
            if origin and not origin == public_url(origin) == f"https://{urlsplit(origin).hostname}/":
                raise ValueError("invalid_origin")


@dataclass(frozen=True)
class Registry:
    rules: tuple[Adapter, ...] = ()

    def __post_init__(self):
        if not isinstance(self.rules, tuple):
            raise ValueError("invalid_site_selection")
        hosts = [host for rule in self.rules for host in rule.hosts]
        if len(hosts) != len(set(hosts)):
            raise ValueError("duplicate_site")
        profiles = self.durations
        if len(profiles) > 32 or any(r.duration and profiles[r.duration[0]] != r.duration[1] for r in self.rules):
            raise ValueError("conflicting_duration")

    @property
    def durations(self):
        return dict(rule.duration for rule in self.rules if rule.duration)

    @property
    def supports_browser(self):
        return any(rule.render for rule in self.rules)

    @property
    def version(self):
        return tuple((r.hosts, r.revision) for r in self.rules)

    def find(self, host):
        # Exact registrations take precedence, then the longest explicit wildcard suffix.
        for rule in self.rules:
            if host in rule.hosts:
                return rule
        matches = ((len(h), r) for r in self.rules for h in r.hosts if h.startswith("*.") and host.endswith(h[1:]))
        return max(matches, default=(0, None))[1]

    def referer(self, host):
        rule = self.find(host)
        return rule.referer if rule else ""

    def duration(self, url):
        rule = self.find(urlsplit(url).hostname)
        return rule.duration if rule else None

    def browser(self, url):
        rule = self.find(urlsplit(url).hostname)
        if rule and rule.browser_target and (known := rule.browser_target(url)):
            if public_url(known) == redact(known) and self.find(urlsplit(known).hostname) is rule:
                return known
        return ""

    def render(self, url, *, timeout):
        if url == self.browser(url):
            return self.find(urlsplit(url).hostname).render(url, timeout=timeout)
        return ""

    def target(self, url):
        clean = target(url)
        return self.browser(clean) or clean

    def redact(self, url):
        base = redact(url)
        rule = self.find(urlsplit(base).hostname)
        if rule and rule.citation:
            cited = rule.citation(url)
            if redact(cited) == base:
                return cited
        return base

    def enrich(self, page, html, http, end, media):
        rule = self.find(urlsplit(page.url).hostname)
        if not rule or not rule.extract or page.status in ("restricted", "login_required") or page.channel == "video":
            return page
        remaining = 2 if media else 1

        def metadata(url):
            nonlocal remaining
            if remaining <= 0 or not rule.api or not public_url(url).startswith(rule.api):
                raise Unsafe("invalid_metadata_request")
            remaining -= 1
            return http.metadata(url, end)

        source = replace(page, url=self.redact(page.url))
        try:
            candidate = rule.extract(source, html, metadata=metadata, media=media)
            if _valid(source, candidate):
                return candidate
        except Exception:
            # Optional parsers cannot turn an independent article into a failed request.
            pass
        return page


def _valid(source, result):
    if (type(result) is not type(source) or result.url != source.url
            or result.status not in ("ok", "partial", "unreadable", "restricted", "login_required")
            or not isinstance(result.title, str) or len(result.title) > 180
            or not isinstance(result.text, str) or len(result.text) > ARTICLE_CHARS
            or not isinstance(result.channel, str) or not 1 <= len(result.channel) <= 48
            or type(result.duration) not in (int, float) or not math.isfinite(result.duration) or result.duration < 0
            or type(result.video_bytes) is not int or result.video_bytes < 0
            or not isinstance(result.video, str) or not isinstance(result.images, tuple) or len(result.images) > 4):
        return False
    if result.status not in ("ok", "partial"):
        return not (result.title or result.text or result.video or result.images)
    urls = (*result.images, result.video) if result.video else result.images
    return all(public_url(url) == url for url in urls)
