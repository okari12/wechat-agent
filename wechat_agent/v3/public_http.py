"""Read a bounded public response. Resolve, validate and pin the destination for every hop."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
import ipaddress
import re
import socket
from threading import BoundedSemaphore
import time
from urllib.parse import unquote_plus, urljoin, urlsplit, urlunsplit

import httpx

from wechat_agent.tools.public_share import public_target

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
    known = public_target(value)
    if known:
        return known
    p = urlsplit(value)
    kept = [item for item in p.query.split("&")
            if not unquote_plus(item.partition("=")[0]).lower().startswith("utm_")]
    return p._replace(query="&".join(kept)).geturl()


def redact(value):
    return urlsplit(public_url(value))._replace(query="").geturl()


def remaining(end):
    left = end - time.monotonic()
    if left <= 0:
        raise TimeoutError()
    return left


class PublicHTTP:
    def __init__(self, *, transport=None, resolve=None):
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

    def get(self, raw, *, end):
        url = public_url(raw)
        for _ in range(6):
            host = urlsplit(url).hostname
            addr = self.pin(url, end)
            pinned = httpx.URL(url).copy_with(host=addr)
            headers = {"Host": host, "Accept-Encoding": "identity", "Accept": "text/html,text/plain,application/rss+xml",
                       "User-Agent": "Mozilla/5.0 (compatible; WechatReader/3.0)"}
            with httpx.Client(transport=self.transport, trust_env=False, follow_redirects=False,
                              timeout=min(6, remaining(end))) as client:
                with client.stream("GET", pinned, headers=headers, extensions={"sni_hostname": host}) as response:
                    if response.is_redirect and "location" in response.headers:
                        url = public_url(urljoin(url, response.headers["location"]))
                        continue
                    if response.status_code != 200:
                        return url, response.status_code, "", ""
                    kind = response.headers.get("content-type", "").partition(";")[0].lower().strip()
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
        raise Unsafe("redirect_limit")
