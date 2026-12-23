"""Read a bounded public response. Resolve, validate and pin the destination for every hop."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import closing, contextmanager, nullcontext
from threading import BoundedSemaphore
from typing import NamedTuple
from urllib.parse import unquote_plus, urljoin, urlsplit, urlunsplit

import httpx

LIMIT = 8 << 20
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


def login_url(url):
    return any(part in {"login", "login.html", "signin", "sign-in", "passport"}
               for part in unquote_plus(urlsplit(url).path).lower().split("/"))


def trace_event_only(event, info):
    """Clear completed/failed httpcore trace payloads without mutating live .started kwargs."""
    if isinstance(event, str) and not event.endswith(".started"):
        info.clear()


class Document(NamedTuple):
    url: str
    status: int
    kind: str = ""
    text: str = ""
    truncated: bool = False


def _read_bounded(response, end, limit, *, html=False, charge=None):
    encoding = response.headers.get("content-encoding", "identity").lower().strip() or "identity"
    length = response.headers.get("content-length")
    # Only uncompressed HTML has a usable prefix without an authentication trailer.
    prefix = html and encoding == "identity"
    if (encoding not in ("identity", "gzip", "deflate") or length is not None
            and (not length.isascii() or not length.isdecimal() or len(length) > 12
                 or not prefix and int(length) > limit)):
        return None
    body, raw_total = bytearray(), 0
    # Even an in-memory transport may cache decoded bytes before validating the gzip trailer.
    if response.is_stream_consumed and not isinstance(response.stream, httpx.ByteStream):
        return None
    chunks = response.stream if response.is_stream_consumed else response.iter_raw()
    codec = None if encoding == "identity" else zlib.decompressobj(
        zlib.MAX_WBITS + (16 if encoding == "gzip" else 0))
    for chunk in chunks:
        remaining(end)
        raw_total += len(chunk)
        if length is not None and raw_total > int(length):
            return None
        if prefix and raw_total >= limit and (length is None or int(length) > limit):
            body.extend(memoryview(chunk)[:limit - len(body)])
            return body, True
        if raw_total > limit:
            return None
        if codec:
            try:
                chunk = codec.decompress(chunk, limit - len(body) + 1)
            except zlib.error:
                return None
            if codec.unused_data or codec.unconsumed_tail:
                return None
        if len(body) + len(chunk) > limit:
            return None
        if charge:
            charge(len(chunk))
        body.extend(chunk)
    # eof includes verification of the checksum/trailer. flush() alone accepts truncated streams.
    if codec and not codec.eof or length is not None and raw_total != int(length):
        return None
    return body, False


_LAN_NETS = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def _egress_proxy(host):
    """Optional operator-configured local/LAN HTTP proxy, respecting NO_PROXY for direct domestic hosts."""
    raw = os.environ.get("WECHAT_V3_PUBLIC_PROXY", "").strip()
    if not raw:
        return ""
    try:
        p = urlsplit(raw)
        ip = ipaddress.ip_address(p.hostname or "")
        if (p.scheme != "http" or not p.port or p.username is not None or p.password is not None
                or p.path not in ("", "/") or p.query or p.fragment
                or not (ip.is_loopback or any(ip in net for net in _LAN_NETS))):
            return ""
    except ValueError:
        return ""
    target_host = host.lower().rstrip(".")
    for entry in (os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or "").split(","):
        rule = entry.strip().lower().rstrip(".")
        if not rule:
            continue
        if rule == "*" or target_host == rule.lstrip(".") or target_host.endswith("." + rule.lstrip(".")):
            return ""
    return f"http://{ip}:{p.port}"


class PublicHTTP:
    def __init__(self, *, transport=None, resolve=None, referer=None):
        from ..policy.egress import destination

        self.destination = destination
        self.referer = referer
        self.transport, self.resolve = transport, resolve or socket.getaddrinfo

    def pin(self, url, end):
        parsed = urlsplit(public_url(url))
        # When routing through an operator-configured HTTP proxy, the proxy resolves DNS remotely;
        # avoid false egress_denied from domestic GFW-poisoned local DNS (e.g. fake 2001:: Teredo IPs).
        if not self.transport and _egress_proxy(parsed.hostname):
            return ""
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
    def stream(self, raw, *, end, accept, redirects=True, host_only="", route=None, private=None):
        url = raw
        for _ in range(6):
            url = self.destination(url, route=route) if route else self.destination(url)
            if route and private is not None:
                private.update(route.private_fields(url))
            host = urlsplit(url).hostname
            if host_only and host != host_only:
                raise Unsafe("outside_requested_site")
            addr = self.pin(url, end)
            proxy = "" if self.transport else _egress_proxy(host)
            agent = route.profile.user_agent if route else ""
            headers = {"Host": host, "Accept-Encoding": "identity", "Accept": accept,
                       "User-Agent": agent or "Mozilla/5.0 (compatible; WechatReader/3.0)"}
            if self.referer and (ref := self.referer(host)):
                headers["Referer"] = ref
            # Use the transport directly. Client.info logs the complete URL, including signed queries.
            options = {"trace": trace_event_only,
                       "timeout": httpx.Timeout(min(6, remaining(end))).as_dict()}
            if proxy:
                request = httpx.Request("GET", httpx.URL(url), headers=headers, extensions=options)
                transport = httpx.HTTPTransport(proxy=proxy, trust_env=False)
            else:
                options["sni_hostname"] = host
                pinned = httpx.URL(url).copy_with(host=addr)
                request = httpx.Request("GET", pinned, headers=headers, extensions=options)
                transport = nullcontext(self.transport) if self.transport else httpx.HTTPTransport(trust_env=False)
            with transport as http, closing(http.handle_request(request)) as response:
                response.request = request
                if redirects and response.is_redirect and "location" in response.headers:
                    from ..sites.content import challenge_url

                    nxt = public_url(urljoin(url, response.headers["location"]))
                    # Stop here. Never submit a challenge token, including to the same host.
                    if challenge_url(nxt) or login_url(nxt):
                        yield redact(nxt), response
                        return
                    if private and urlsplit(nxt).hostname != host:
                        raise Unsafe("egress_denied")
                    if route:
                        route = route.follow(nxt)
                    url = route.initial if route else nxt
                    continue
                yield url, response
                return
        raise Unsafe("redirect_limit")

    def get(self, raw, *, end, host_only="", route=None, private=None):
        from ..sites.content import challenge_url
        from ..sites.requests import Request

        if route is not None and not isinstance(route, Request):
            raise Unsafe("egress_denied")
        if challenge_url(public_url(raw)):
            return Document(redact(raw), 403)
        with self.stream(raw, end=end, accept="text/html,text/plain,application/rss+xml",
                         host_only=host_only, route=route, private=private) as (url, response):
            if challenge_url(url) or response.headers.get("cf-mitigated") == "challenge":
                return Document(redact(url), 403)
            if response.status_code != 200:
                return Document(url, response.status_code)
            kind = response.headers.get("content-type", "").partition(";")[0].lower().strip()
            if kind == "video/mp4":
                return Document(url, 200, kind)
            if kind not in ("text/html", "text/plain", "application/xhtml+xml", "application/rss+xml",
                            "text/xml", "application/xml"):
                length = response.headers.get("content-length", "")
                size = length if length.isascii() and length.isdecimal() and len(length) <= 12 else ""
                return Document(url, 415, kind, size)
            data = _read_bounded(response, end, LIMIT, html=kind == "text/html")
            if data is None:
                return Document(url, 413)
            body, partial = data
            encoding = (response.charset_encoding or "utf-8").lower()
            encoding = encoding if encoding in ("utf-8", "gb2312", "gbk", "gb18030", "big5") else "utf-8"
            return Document(url, 200, kind, body.decode(encoding, errors="ignore" if partial else "replace"), partial)

    def metadata(self, url, end):
        with self.stream(url, end=end, accept="application/json", redirects=False) as (final, response):
            if (final != url or response.status_code != 200
                    or response.headers.get("content-type", "").split(";")[0] != "application/json"):
                return {}
            data = _read_bounded(response, end, 256 * 1024)
            if data is None:
                return {}
            result = json.loads(data[0])
            return result if isinstance(result, dict) else {}

    def download(self, raw, file, *, end, kind, limit, route=None):
        from ..sites.requests import MediaRequest

        if route is not None and not isinstance(route, MediaRequest):
            raise Unsafe("egress_denied")
        types = {"video": ("video/mp4", "application/octet-stream"),
                 "image": ("image/jpeg", "image/png", "image/webp", "image/gif")}.get(kind)
        if not types or type(limit) is not int or not 0 < limit <= 200 * 1024**2:
            raise Unsafe("invalid_limit")
        with self.stream(raw, end=end, accept=",".join(types), route=route) as (url, response):
            if response.status_code == 401 or login_url(url):
                raise Unsafe("login_required")
            from ..sites.content import challenge_url
            if challenge_url(url) or response.status_code in (403, 429) or response.headers.get("cf-mitigated") == "challenge":
                raise Unsafe("restricted")
            mime = response.headers.get("content-type", "").partition(";")[0].lower().strip()
            if (response.status_code != 200 or mime not in types or response.headers.get("content-range")
                    or response.headers.get("content-encoding", "identity").lower() != "identity"):
                raise Unsafe("media_unreadable")
            size = response.headers.get("content-length")
            if size is not None and (not size.isascii() or not size.isdecimal() or len(size) > 12
                                     or not 0 < int(size) <= limit):
                raise Unsafe("media_too_large")
            total = 0
            for chunk in response.iter_bytes():
                remaining(end)
                total += len(chunk)
                if total > limit:
                    raise Unsafe("media_too_large")
                if file.write(chunk) != len(chunk):
                    raise OSError("incomplete_write")
            if not total or size is not None and int(size) != total:
                raise Unsafe("media_unreadable")
            return total
