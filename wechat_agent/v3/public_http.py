"""Read a bounded public response. Resolve, validate and pin the destination for every hop."""
from __future__ import annotations

import ipaddress
import json
import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import contextmanager
from threading import BoundedSemaphore
from urllib.parse import unquote_plus, urljoin, urlsplit, urlunsplit

import httpx

LIMIT = 2 << 20
_DNS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="v3-public-dns")
_SLOTS = BoundedSemaphore(4)


class Unsafe(ValueError):
    pass


def public_url(value):
    if (not isinstance(value, str) or len(value) > 2048 or "\\" in value or not value.isprintable()
            or any(c.isspace() for c in value)):
        raise Unsafe("invalid_url")
    try:
        p = urlsplit(value)
        port, host = p.port, p.hostname
        if (not host or p.scheme not in ("http", "https") or p.username is not None or p.password is not None
                or port not in (None, 443 if p.scheme == "https" else 80)):
            raise Unsafe("invalid_url")
        ascii_host = host.encode("idna").decode().lower().rstrip(".")
        labels = ascii_host.split(".")
        if (len(labels) < 2 or len(ascii_host) > 253 or labels[-1].isdigit()
                or labels[-1] in ("localhost", "internal", "local", "lan", "onion")
                or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", lab) for lab in labels)):
            raise Unsafe("invalid_url")
        return urlunsplit((p.scheme, ascii_host, p.path or "/", p.query, ""))
    except (ValueError, UnicodeError):
        raise Unsafe("invalid_url") from None


def target(value):
    value = public_url(value)
    p = urlsplit(value)
    kept = [
        item
        for item in p.query.split("&")
        if not unquote_plus(item.partition("=")[0]).lower().startswith("utm_")
        and unquote_plus(item.partition("=")[0]).casefold() != "share_token"
    ]
    return p._replace(query="&".join(kept)).geturl()


def redact(value):
    return urlsplit(public_url(value))._replace(query="").geturl()


def remaining(end):
    left = end - time.monotonic()
    if left <= 0:
        raise TimeoutError()
    return left


class PublicHTTP:
    def __init__(self, *, transport=None, resolve=None, referer=None):
        from .egress import destination

        self.destination = destination
        self.referer = referer
        self.transport, self.resolve = transport, resolve or socket.getaddrinfo

    def pin(self, url, end):
        parsed = urlsplit(public_url(url))
        if not _SLOTS.acquire(timeout=min(1, remaining(end))):
            raise TimeoutError()
        work = _DNS.submit(self.resolve, parsed.hostname, 443 if parsed.scheme == "https" else 80,
                           type=socket.SOCK_STREAM)
        work.add_done_callback(lambda _: _SLOTS.release())
        try:
            replies = work.result(timeout=min(3, remaining(end)))
        except FutureTimeout:
            raise TimeoutError() from None
        ips = [ipaddress.ip_address(r[4][0]) for r in replies]
        if not ips or any(not i.is_global or i.is_multicast or i.is_reserved or i.is_loopback
                          or i.is_link_local or (i.version == 6 and (i.ipv4_mapped or i.sixtofour or i.teredo))
                          for i in ips):
            raise Unsafe("nonpublic")
        return str(min(ips, key=lambda ip: ip.version))

    @contextmanager
    def stream(self, raw, *, end, accept, redirects=True, host_only=""):
        url = self.destination(raw)
        for _ in range(6):
            host = urlsplit(url).hostname
            if host_only and host != host_only:
                raise Unsafe("outside_requested_site")
            addr = self.pin(url, end)
            pinned = httpx.URL(url).copy_with(host=addr)
            headers = {"Host": host, "Accept-Encoding": "identity", "Accept": accept,
                       "User-Agent": "Mozilla/5.0 (compatible; WechatReader/3.0)"}
            if self.referer and (ref := self.referer(host)):
                headers["Referer"] = ref
            with (
                httpx.Client(
                    transport=self.transport,
                    trust_env=False,
                    follow_redirects=False,
                    timeout=min(6, remaining(end)),
                ) as client,
                client.stream("GET", pinned, headers=headers, extensions={"sni_hostname": host}) as response,
            ):
                if redirects and response.is_redirect and "location" in response.headers:
                    url = self.destination(urljoin(url, response.headers["location"]))
                    continue
                yield url, response
                return
        raise Unsafe("redirect_limit")

    def get(self, raw, *, end, host_only=""):
        with self.stream(raw, end=end, accept="text/html,text/plain,application/rss+xml",
                         host_only=host_only) as (url, response):
            if response.status_code != 200:
                return url, response.status_code, "", ""
            kind = response.headers.get("content-type", "").partition(";")[0].lower().strip()
            if kind == "video/mp4":
                return url, 200, kind, ""
            if kind not in ("text/html", "text/plain", "application/xhtml+xml", "application/rss+xml",
                            "text/xml", "application/xml"):
                return url, 415, "", ""
            if (int(response.headers.get("content-length", "0")) > LIMIT
                    or response.headers.get("content-encoding", "identity").lower() != "identity"):
                return url, 413, "", ""
            body = bytearray()
            for chunk in response.iter_bytes():
                remaining(end)
                if len(body) + len(chunk) > LIMIT:
                    return url, 413, "", ""
                body.extend(chunk)
            encoding = (response.charset_encoding or "utf-8").lower()
            encoding = encoding if encoding in ("utf-8", "gb2312", "gbk", "gb18030", "big5") else "utf-8"
            return url, 200, kind, body.decode(encoding, errors="replace")

    def metadata(self, url, end):
        with self.stream(url, end=end, accept="application/json", redirects=False) as (final, response):
            if (final != url or response.status_code != 200
                    or response.headers.get("content-type", "").split(";")[0] != "application/json"
                    or response.headers.get("content-encoding", "identity") != "identity"):
                return {}
            data = bytearray()
            for chunk in response.iter_bytes():
                remaining(end)
                if len(data) + len(chunk) > 256*1024:
                    return {}
                data.extend(chunk)
            result = json.loads(data)
            return result if isinstance(result, dict) else {}

    def download(self, raw, file, *, end, kind, limit):
        types = {"video": ("video/mp4", "application/octet-stream"),
                 "image": ("image/jpeg", "image/png", "image/webp")}.get(kind)
        if not types or type(limit) is not int or not 0 < limit <= 200 * 1024**2:
            raise Unsafe("invalid_limit")
        with self.stream(raw, end=end, accept=",".join(types)) as (_, response):
            mime = response.headers.get("content-type", "").partition(";")[0].lower().strip()
            if (response.status_code != 200 or mime not in types or response.headers.get("content-range")
                    or response.headers.get("content-encoding", "identity").lower() != "identity"):
                raise Unsafe("media_unreadable")
            size = response.headers.get("content-length")
            if size is not None and (not size.isascii() or not size.isdecimal() or len(size) > 12
                                     or not 0 < int(size) <= limit):
                raise Unsafe("media_limit")
            total = 0
            for chunk in response.iter_bytes():
                remaining(end)
                total += len(chunk)
                if total > limit:
                    raise Unsafe("media_limit")
                if file.write(chunk) != len(chunk):
                    raise OSError("incomplete_write")
            if not total or size is not None and int(size) != total:
                raise Unsafe("media_unreadable")
            return total
