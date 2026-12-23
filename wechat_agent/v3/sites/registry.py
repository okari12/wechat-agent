"""Local public-reader adapters. No plugin loading from messages, files or import strings."""
from __future__ import annotations

import math
import re
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field, replace
from urllib.parse import urlsplit

from ..context.excerpts import ARTICLE_CHARS
from ..contracts import MAX_SHARE_IMAGES, MAX_VIDEO_CANDIDATES
from ..web.http import Unsafe, public_url, redact, target
from .requests import MediaScope, Request, RequestProfile


@dataclass(frozen=True)
class Adapter:
    hosts: tuple[str, ...]
    revision: int = 1
    extract: Callable | None = None
    browser_target: Callable | None = None
    citation: Callable | None = None
    login: bool = False
    referer: str = ""
    api: str = ""
    duration: tuple[str, int] | None = None
    request_profile: RequestProfile = field(default_factory=RequestProfile)
    media_hosts: tuple[str, ...] = ()

    def __post_init__(self):
        if (not isinstance(self.hosts, tuple) or not self.hosts or type(self.revision) is not int
                or self.revision < 1 or (self.browser_target is not None and not callable(self.browser_target))):
            raise ValueError("invalid_adapter")
        if self.duration is not None and (
            not isinstance(self.duration, tuple) or len(self.duration) != 2
            or not isinstance(self.duration[0], str) or not re.fullmatch("[a-z][a-z0-9_]{0,31}", self.duration[0])
            or type(self.duration[1]) is not int or not 1 <= self.duration[1] <= 1800
        ):
            raise ValueError("invalid_duration")
        if not isinstance(self.request_profile, RequestProfile) or not isinstance(self.media_hosts, tuple):
            raise TypeError("invalid_request_profile")
        for host in (*self.hosts, *self.media_hosts):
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
        if not isinstance(self.rules, tuple) or any(not isinstance(r, Adapter) for r in self.rules):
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

    def browser_target(self, url):
        rule = self.find(urlsplit(url).hostname)
        if (rule and rule.browser_target and (known := rule.browser_target(url))
                and public_url(known) == redact(known) and self.find(urlsplit(known).hostname) is rule):
            return known
        return ""

    def fetch_url(self, url):
        clean = target(url)
        rule = self.find(urlsplit(clean).hostname)
        if rule and rule.request_profile.resource and rule.request_profile.resource(urlsplit(clean)):
            return clean
        return self.browser_target(clean) or clean

    def request(self, url, *, event=()):
        """Only share_sources rows yield a nonempty binding. Search hits remain untrusted."""
        clean = self.fetch_url(url)
        rule = self.find(urlsplit(clean).hostname)
        if not rule or rule.request_profile == RequestProfile():
            return None
        origin = "user_shared" if event else "model_generated"
        return Request(origin, clean, rule.hosts, rule.request_profile, event)

    def citation_url(self, url):
        base = redact(url)
        rule = self.find(urlsplit(base).hostname)
        if rule and rule.citation:
            cited = rule.citation(url)
            if redact(cited) == base:
                return cited
        return base

    browser, target, redact = browser_target, fetch_url, citation_url

    def enrich(self, page, html, http, end, media):
        rule = self.find(urlsplit(page.url).hostname)
        if not rule or page.status in ("restricted", "login_required") or page.channel == "video":
            return page
        if not rule.extract:
            if rule.media_hosts and page.images:
                # The share pipeline drops tracking parameters before fetching its attachments.
                public = self.citation_url(page.url)
                return replace(page, url=public, media_scope=MediaScope(public, rule.media_hosts, page.images))
            return page
        remaining = 2 if media else 1

        def metadata(url):
            nonlocal remaining
            if remaining <= 0 or not rule.api or not public_url(url).startswith(rule.api):
                raise Unsafe("invalid_metadata_request")
            remaining -= 1
            return http.metadata(url, end)

        source = replace(page, url=self.citation_url(page.url))
        if rule.media_hosts:
            # Unbound OpenGraph tags are not evidence of a specific post's media.
            source = replace(source, images=(), video="", video_candidates=(), videos=(), media_scope=None)
        # Optional parsers cannot turn an independent article into a failed request.
        with suppress(Exception):
            candidate = rule.extract(source, html, metadata=metadata, media=media)
            if _valid(source, candidate):
                if rule.media_hosts and candidate is not source:
                    links = (*candidate.images, candidate.video, *candidate.video_candidates,
                             *(u for _, cs in candidate.videos for u in cs))
                    return replace(candidate, media_scope=MediaScope(source.url, rule.media_hosts, links))
                return candidate
        return source


def _valid(source, result):
    if (type(result) is not type(source) or result.url != source.url
            or result.status not in ("ok", "partial", "unreadable", "restricted", "login_required")
            or not isinstance(result.title, str) or len(result.title) > 180
            or not isinstance(result.text, str) or len(result.text) > ARTICLE_CHARS
            or not isinstance(result.channel, str) or not 1 <= len(result.channel) <= 48
            or type(result.duration) not in (int, float) or not math.isfinite(result.duration) or result.duration < 0
            or type(result.video_bytes) is not int or result.video_bytes < 0
            or not isinstance(result.video, str) or not isinstance(result.images, tuple) or len(result.images) > MAX_SHARE_IMAGES
            or not isinstance(result.video_candidates, tuple) or len(result.video_candidates) > MAX_VIDEO_CANDIDATES
            or result.video_candidates and result.video_candidates[0] != result.video):
        return False
    if result.status not in ("ok", "partial"):
        return not (result.title or result.text or result.video or result.images)
    urls = (*result.images, result.video, *result.video_candidates) if result.video else result.images
    return all(public_url(url) == url for url in urls)
