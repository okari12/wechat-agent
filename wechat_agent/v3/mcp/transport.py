"""One short-lived MCP connection. No inherited credentials, redirects, cookies or stderr."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import selectors
import signal
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from urllib.parse import urlsplit

import httpx

from ..policy.egress import destination
from ..web.http import PublicHTTP, remaining

MAX_BODY = 6 << 20
MAX_META = 128 << 10
_MAX_SECONDS = 15
_SLOT = threading.BoundedSemaphore(1)


class Fault(Exception):
    """Only a host-defined status may cross the boundary."""


def check_url(url, private):
    if not url.isprintable() or any(c.isspace() for c in url):
        raise ValueError
    p = urlsplit(url)
    if p.username is not None or p.password is not None or p.query or p.fragment or not url.isascii():
        raise ValueError
    if private:
        ip = ipaddress.ip_address(p.hostname)
        networks = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
        if ("%" in p.hostname or not (ip.is_loopback or any(ip in ipaddress.ip_network(n) for n in networks))
                or not p.port or p.scheme not in ("http", "https") or "\\" in url):
            raise ValueError
    else:
        return destination(url)
    return url


@contextmanager
def slot():
    if os.name != "posix":
        raise Fault("service_unavailable")
    if not _SLOT.acquire(blocking=False):
        raise Fault("mcp_busy")
    try:
        import fcntl

        path = Path(gettempdir()) / f"wechat-v3-mcp-{os.getuid()}.lock"
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Fault("mcp_busy") from None
            yield
        finally:
            os.close(fd)
    finally:
        _SLOT.release()


@contextmanager
def stdio(server, end):
    with TemporaryDirectory(prefix="wx-mcp-") as root:
        env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": root, "TMPDIR": root, **server.env}
        with subprocess.Popen(
            server.command, env=env, cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0, start_new_session=True,
        ) as proc:
            try:
                yield Pipe(proc, end)
            finally:
                # Kill the group even if the leader exited first and a child holds its pipes.
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=.4)


class Pipe:
    def __init__(self, proc, end):
        self.proc, self.end, self.buffer = proc, end, bytearray()
        self.version = ""

    def wait(self, stream, mode):
        with selectors.DefaultSelector() as sel:
            sel.register(stream, mode)
            if not sel.select(remaining(self.end)):
                raise TimeoutError

    def exchange(self, data, limit):
        msg = memoryview(data + b"\n")
        os.set_blocking(self.proc.stdin.fileno(), False)
        while msg:
            self.wait(self.proc.stdin, selectors.EVENT_WRITE)
            msg = msg[os.write(self.proc.stdin.fileno(), msg):]
        if limit == 0:
            return b""
        while b"\n" not in self.buffer:
            self.wait(self.proc.stdout, selectors.EVENT_READ)
            raw = os.read(self.proc.stdout.fileno(), 65536)
            if not raw:
                raise Fault("service_unavailable")
            self.buffer.extend(raw)
            if len(self.buffer) > limit + 65536:
                raise Fault("media_too_large")
        line, _, self.buffer = self.buffer.partition(b"\n")
        if len(line) > limit:
            raise Fault("media_too_large")
        return bytes(line)


@contextmanager
def _private_exchange():
    """httpcore debug tracing includes response headers. Keep other threads' logs intact."""
    thread = threading.get_ident()
    loggers = [logging.getLogger(name) for name in ("httpx", "httpcore.http11", "httpcore.connection", "httpcore.http2")]

    def outside(record):
        return record.thread != thread

    for logger in loggers:
        logger.addFilter(outside)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeFilter(outside)


class HTTP:
    """Streamable HTTP. A fresh pinned client per POST prevents cookie or origin carryover."""

    def __init__(self, server, end):
        self.server, self.end = server, end
        self.version = ""
        self.session = ""

    def exchange(self, data, limit):
        url = self.server.url
        p = urlsplit(check_url(url, self.server.private))
        ip = p.hostname if self.server.private else PublicHTTP().pin(url, self.end)
        headers = {"Host": p.netloc, "Content-Type": "application/json", "Accept-Encoding": "identity",
                   "Accept": "application/json, text/event-stream", **self.server.headers}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        if self.version:
            headers["MCP-Protocol-Version"] = self.version
        pinned = httpx.URL(url).copy_with(host=ip)
        timeout = remaining(self.end)
        with _private_exchange():
            return asyncio.run(asyncio.wait_for(self._request(pinned, p.hostname, headers, data, limit), timeout))

    async def _request(self, url, host, headers, data, limit):
        async with (
            httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=remaining(self.end)) as client,
            client.stream("POST", url, headers=headers, content=data, extensions={"sni_hostname": host}) as response,
        ):
            if response.status_code in (401, 403):
                raise Fault("permission_denied")
            if response.status_code == 429:
                raise Fault("rate_limited")
            if response.status_code not in ((200,) if limit else (200, 202, 204)):
                raise Fault("service_unavailable")
            if session := response.headers.get("mcp-session-id"):
                if (len(session) > 256 or not all("!" <= c <= "~" for c in session)
                        or self.session and session != self.session):
                    raise Fault("mcp_protocol")
                self.session = session
            if not limit:
                return b""
            mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            if (response.headers.get("content-encoding", "identity").lower() != "identity"
                    or mime not in ("application/json", "text/event-stream")):
                raise Fault("mcp_protocol")
            if int(response.headers.get("content-length", 0)) > limit:
                raise Fault("media_too_large")
            raw = bytearray()
            total = 0
            async for chunk in response.aiter_raw():
                remaining(self.end)
                total += len(chunk)
                if total > limit:
                    raise Fault("media_too_large")
                raw.extend(chunk)
                if mime == "text/event-stream" and (event := _event(raw)):
                    return event
            if mime == "text/event-stream":
                raise Fault("mcp_protocol")
            return bytes(raw)


def _event(raw):
    """Stop at the first complete data event. Do not wait for the server to close the stream."""
    while True:
        end = raw.find(b"\n\n")
        if end < 0:
            end = raw.find(b"\r\n\r\n")
        if end < 0:
            return None
        lines = raw[:end].splitlines()
        del raw[:end + (4 if raw[end] == 13 else 2)]
        data = [line[5:].lstrip() for line in lines if line.startswith(b"data:")]
        if data:
            return b"\n".join(data)


@contextmanager
def connection(server, timeout):
    end = time.monotonic() + min(timeout, _MAX_SECONDS) - .55
    remaining(end)
    with slot():
        if server.command:
            with stdio(server, end) as pipe:
                yield pipe
        else:
            yield HTTP(server, end)
