"""Operator-owned JSON ports. Never proxy a URL supplied by an event or the model."""
from __future__ import annotations

import ipaddress
import json
import re
import time
from urllib.parse import unquote, urlsplit

import httpx

from ..activity import diagnostics
from ..contracts import MAX_SHARE_IMAGES, MAX_VIDEO_CANDIDATES, digest
from ..web.external import Result
from ..web.http import Unsafe, public_url, trace_event_only
from ..web.reader import Page
from .social import _urls

_LAN = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def _origin(value):
    p = urlsplit(value)
    ip = ipaddress.ip_address(p.hostname or "")
    if (value != value.strip() or any(not c.isprintable() for c in value) or "%" in value
            or p.scheme not in ("http", "https") or p.username is not None or p.password is not None
            or p.port == 0 or p.path not in ("", "/") or p.query or p.fragment
            or not (ip.is_loopback or any(ip in net for net in _LAN))):
        raise ValueError("invalid_local_endpoint")
    host = f"[{ip}]" if ip.version == 6 else str(ip)
    return f"{p.scheme}://{host}" + (f":{p.port}" if p.port else "")


class LocalPort:
    def __init__(self, origin, *, daily=1000, per_scope=250, transport=None):
        self._origin = _origin(origin)
        self.identity = digest(self._origin)
        self.loopback = ipaddress.ip_address(urlsplit(self._origin).hostname).is_loopback
        if daily == per_scope == 0:
            daily, per_scope = 1000, 250
        if not 1 <= per_scope <= daily <= 100_000:
            raise ValueError("invalid_public_service")
        self.daily, self.per_scope, self._transport = daily, per_scope, transport

    def request(self, path, timeout, parse, *, params=None, payload=None):
        if timeout <= 0:
            return Result("read_timeout")
        end = time.monotonic() + timeout
        try:
            with (
                httpx.Client(trust_env=False, follow_redirects=False, transport=self._transport,
                             timeout=httpx.Timeout(timeout, connect=min(1, timeout))) as client,
                client.stream("GET" if params else "POST", self._origin + path, params=params, json=payload,
                              headers={"Accept": "application/json", "Accept-Encoding": "identity"},
                              extensions={"trace": trace_event_only}) as response,
            ):
                if response.status_code != 200:
                    return Result(diagnostics.transport(response.status_code))
                if (response.headers.get("content-encoding", "identity").lower() != "identity"
                        or response.headers.get("content-type", "").split(";")[0].strip() != "application/json"):
                    return Result("empty_result")
                raw = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    if len(raw) + len(chunk) > 2 << 20:
                        return Result("media_too_large")
                    if time.monotonic() >= end:
                        return Result("read_timeout")
                    raw.extend(chunk)
            data = json.loads(raw)
            return parse(data) if isinstance(data, dict) else Result("empty_result")
        except httpx.TimeoutException:
            return Result("read_timeout")
        except (httpx.HTTPError, OSError):
            return Result("connection_error")
        except (TypeError, ValueError, KeyError, AttributeError, RecursionError):
            return Result("empty_result")


class SearXNG(LocalPort):
    name = "searxng"

    def search_key(self, query, *, media):
        return ("images:" if media else "general:") + query

    def search(self, query, token, timeout, *, media=False):
        if token:
            return Result("invalid_arguments")

        def parse(data):
            pages, images, seen = [], [], set()
            for hit in (data.get("results") or [])[:40]:
                if not isinstance(hit, dict):
                    continue
                if media and len(images) < MAX_SHARE_IMAGES:
                    try:
                        image = public_url(hit.get("img_src"))
                    except Unsafe:
                        pass
                    else:
                        if image not in images:
                            images.append(image)
                try:
                    url = public_url(hit.get("url"))
                except Unsafe:
                    continue
                title, body = hit.get("title"), hit.get("content")
                if len(pages) < 5 and url not in seen and isinstance(title, str) and title.strip():
                    seen.add(url)
                    pages.append(Page("ok", url, title[:160], body[:500] if isinstance(body, str) else "", self.name))
            return Result("ok" if pages or images else "empty_result", tuple(pages), images=tuple(images))

        return self.request("/search", min(5, timeout), parse,
                            params={"q": query, "format": "json", "categories": "images" if media else "general"})


# An RPC selects one operation and an opaque ID, never an arbitrary fetch endpoint.
_WORKS = {
    "kuaishou": ("https://www.kuaishou.com/short-video/", r"[0-9A-Za-z_-]{6,48}"),
    "douyin": ("https://www.douyin.com/video/", r"[0-9]{10,20}"),
    "xiaohongshu": ("https://www.xiaohongshu.com/explore/", r"[0-9a-fA-F]{16,32}"),
}


class Amagi(LocalPort):
    name = "amagi"

    @staticmethod
    def identify(url):
        p = urlsplit(url)
        path, _, ident = p.path.rstrip("/").rpartition("/")
        if p.hostname in ("kuaishou.com", "www.kuaishou.com", "m.kuaishou.com", "v.m.chenzhongtech.com") and path in (
                "/short-video", "/photo", "/fw/photo"):
            site = "kuaishou"
        elif p.hostname in ("www.douyin.com", "douyin.com", "www.iesdouyin.com", "iesdouyin.com") and path in (
                "/video", "/share/video", "/note"):
            site = "douyin"
        elif p.hostname in ("www.xiaohongshu.com", "xiaohongshu.com") and path in ("/explore", "/discovery/item", "/item"):
            site = "xiaohongshu"
        else:
            return None
        return (site, ident) if re.fullmatch(_WORKS[site][1], ident) else None

    def supplement(self, page, media, route):
        if page.status in ("login_required", "restricted") or page.truncated or page.video:
            return None
        work = self.identify(page.url)
        if not work or work[0] == "xiaohongshu" and not route:
            return None
        if work[0] == "kuaishou" or not page.text or media and not page.images:
            return work
        return None

    def resolve(self, site, value, timeout, *, command=False, route=None):
        if site not in _WORKS:
            return Result("invalid_arguments")
        prefix, pattern = _WORKS[site]
        payload = {"code" if command else "id": value}
        private = set()
        if site == "xiaohongshu":
            # Only an event-bound, validated public note parameter for this exact note.
            if not (self.loopback and route and route.binding and route.origin == "user_shared"
                    and self.identify(route.initial) == (site, value)):
                return Result("empty_result")
            private = route.private_fields(route.initial)
            token = next((unquote(item.removeprefix("xsec_token=")) for item in urlsplit(route.initial).query.split("&")
                          if item.startswith("xsec_token=")), "")
            if not token or token not in private:
                return Result("empty_result")
            payload["xsec_token"] = token

        def parse(obj):
            if obj.get("status") not in ("ok", "id_only"):
                return Result("access_wall" if obj.get("status") == "restricted" else "empty_result")
            ident = obj.get("id", "")
            if not isinstance(ident, str) or not re.fullmatch(pattern, ident) or not command and value != ident:
                return Result("empty_result")
            url = prefix + ident
            if obj["status"] == "id_only":
                return Result("empty_result", target=url)
            text, title = obj.get("text", ""), obj.get("title", "")
            videos = _urls(obj.get("videos"), MAX_VIDEO_CANDIDATES)
            images = _urls(obj.get("images"), MAX_SHARE_IMAGES)
            if not all(isinstance(v, str) for v in (title, text)) or not (text or images or videos):
                return Result("empty_result", target=url)
            duration = obj.get("duration")
            seconds = duration if type(duration) in (int, float) and 0 < duration < 864000 else 0
            page = Page("ok" if text else "partial", url, title[:160], text[:8000], self.name,
                        video=videos[0] if videos else "", video_candidates=videos, images=images, duration=seconds)
            return Result("ok", (page.without_secrets(private) if private else page,))

        return self.request(f"/{site}/resolve", min(8, timeout), parse, payload=payload)
