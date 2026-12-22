"""Read-only Chromium port. Only this host broker can fetch bytes, never the page or its driver."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from base64 import b64decode, b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from urllib.parse import urljoin, urlsplit

import httpx

from ..contracts import Rejected
from ..media import library as media
from ..sites.content import challenge_url
from ..workspace import assets
from .http import Unsafe, _read_bounded, login_url, public_url, remaining

LIMIT = 2 << 20  # Per Chromium resource. The static reader handles large articles.
MAX_SECONDS = 20
MAX_SCROLL = 3
MAX_PNG = min(media.MAX_BYTES, assets.MAX_IMAGE)
MAX_REQUESTS = 32
PARALLEL = 3
SUBRESOURCE_S = 2.5
SUBRESOURCE_WINDOW_S = 4.5
MAX_TOTAL = 6 << 20
WORKER = Path(__file__).with_name("browser_worker.py")
_SLOT = threading.BoundedSemaphore(1)
_TYPES = {
    "document": {"text/html", "application/xhtml+xml", "text/plain"},
    "script": {"application/javascript", "text/javascript", "application/ecmascript", "application/x-javascript"},
    "stylesheet": {"text/css"},
    "fetch": {"application/json", "text/plain", "text/html"},
    "xhr": {"application/json", "text/plain", "text/html"},
    "image": {"image/png", "image/jpeg", "image/webp", "image/gif", "image/svg+xml", "image/avif"},
}


@dataclass(frozen=True)
class Rendered:
    status: str
    url: str = ""
    title: str = ""
    text: str = ""
    png: bytes = b""
    next_url: str = ""
    nodes: tuple[dict, ...] = field(default=(), repr=False)
    videos: tuple[str, ...] = field(default=(), repr=False)
    detail: str = ""
    name = "browser"  # Cursor namespace, distinct from search and site-specific readers.


class Stop(Exception):
    """A closed status code. Never pass request, response, or exception details to the caller."""


def barrier(url):
    if challenge_url(url):
        return "blocked"
    if login_url(url):
        return "login_required"
    return ""


class Broker:
    """One call's network budget. The worker supplies no HTTP headers, cookies, methods or body."""

    def __init__(self, http, end, inspect, guard, origin=None):
        self.http, self.end, self.inspect, self.guard = http, end, inspect, guard
        self.count = self.total = 0
        self.failure = self.document_url = ""
        self.origin = origin
        self.videos = []
        self.lock = threading.Lock()
        self.resources_end = None

    def continuation(self, candidate):
        if not candidate or candidate == self.document_url:
            return ""
        try:
            url = self.http.destination(public_url(candidate))
        except (Unsafe, Rejected):
            return ""
        if barrier(url) or urlsplit(url)[:2] != urlsplit(self.document_url)[:2]:
            return ""
        return url if url != self.document_url else ""

    def _charge(self, size):
        # Charge decoded chunks under one shared ceiling, including simultaneous responses.
        with self.lock:
            if size + self.total > MAX_TOTAL:
                raise Stop("media_too_large")
            self.total += size

    def fetch(self, kind, raw):
        if kind not in _TYPES:
            return None
        end = self.end
        if kind != "document":
            # A queue of slow scripts shares one time window, leaving room for the DOM snapshot.
            with self.lock:
                now = time.monotonic()
                if self.resources_end is None:
                    self.resources_end = min(end - .6, now + SUBRESOURCE_WINDOW_S)
                end = min(self.resources_end, now + SUBRESOURCE_S)
        try:
            return self._fetch(kind, raw, end)
        except (TimeoutError, httpx.HTTPError, OSError):
            if kind == "document":
                raise
            return None

    def _fetch(self, kind, raw, end):
        for _ in range(6):
            remaining(end)
            self.guard()
            url = public_url(raw)
            if kind == "document" and (reason := barrier(url)):
                raise Stop(reason)
            url = self.http.destination(url)
            if kind == "document" and self.origin and urlsplit(url)[:2] != self.origin:
                raise Stop("policy_denied")
            with self.lock:
                if self.failure:
                    raise Stop(self.failure)
                if kind == "document" and self.document_url:
                    raise Stop("blocked")
                if self.count >= MAX_REQUESTS:
                    raise Stop("budget_exhausted")
                self.count += 1
            # Pin every hop. Never forward Location, Set-Cookie, CORS or refresh headers to Chromium.
            with self.http.stream(url, end=end, accept=",".join(sorted(_TYPES[kind])),
                                  redirects=False) as (address, response):
                headers = response.headers
                if headers.get("cf-mitigated") == "challenge":
                    raise Stop("blocked")
                if response.status_code == 401:
                    raise Stop("login_required")
                if response.status_code in (403, 429):
                    if kind != "document":
                        return None
                    raise Stop("blocked")
                if response.is_redirect and "location" in headers:
                    raw = urljoin(address, headers["location"])
                    continue
                mime = headers.get("content-type", "").partition(";")[0].strip().lower()
                if kind in ("fetch", "xhr") and response.status_code == 200 and mime == "video/mp4":
                    with self.lock:
                        if len(self.videos) < 4:
                            self.videos.append(address)
                    return None  # Metadata only. Never stream video through the render process.
                if (response.status_code != 200 or mime not in _TYPES[kind]
                        or "attachment" in headers.get("content-disposition", "").lower()):
                    if kind == "document":
                        raise Stop("empty_result")
                    return None
                payload = _read_bounded(response, end, LIMIT, charge=self._charge)
                if payload is None:
                    raise Stop("media_too_large")
                data, _ = payload
                if mime in _TYPES["document"]:
                    charset = (response.charset_encoding or "utf-8").lower()
                    if charset not in ("utf-8", "gbk", "gb18030", "gb2312", "big5"):
                        charset = "utf-8"
                    text = data.decode(charset, "replace")
                    self.inspect(address, mime, text)
                    data = text.encode()
                    if len(data) > LIMIT:
                        raise Stop("media_too_large")
                    mime += ";charset=utf-8"
                if kind == "document":
                    self.document_url = address
                return {"url": address, "mime": mime, "data": b64encode(data).decode("ascii")}
        raise Stop("blocked")


@contextmanager
def _slot():
    """flock also covers independently launched adapter/service processes for this service user."""
    if os.name != "posix" or not _SLOT.acquire(blocking=False):
        raise Stop("browser_busy" if os.name == "posix" else "service_unavailable")
    try:
        import fcntl

        path = Path(gettempdir()) / f"wechat-v3-browser-{os.getuid()}.lock"
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Stop("browser_busy") from None
            yield
        finally:
            os.close(fd)
    finally:
        _SLOT.release()


def _environment(root):
    default = Path.home() / ("Library/Caches" if sys.platform == "darwin" else ".cache")
    cache = Path(os.environ.get("XDG_CACHE_HOME") or default) / "ms-playwright"
    env = {"HOME": root, "TMPDIR": root, "LANG": "C.UTF-8", "PATH": "/usr/bin:/bin",
           "PLAYWRIGHT_BROWSERS_PATH": os.environ.get("PLAYWRIGHT_BROWSERS_PATH", str(cache))}
    if binary := os.environ.get("WECHAT_V3_CHROMIUM"):
        if not Path(binary).is_absolute() or not Path(binary).is_file() or not os.access(binary, os.X_OK):
            raise Stop("service_unavailable")
        env["WECHAT_V3_CHROMIUM"] = binary
    return env


def _signal_group(pid, sig):
    if pid > 1 and pid != os.getpgrp():
        try:
            os.killpg(pid, sig)
        except ProcessLookupError:
            pass


def _cleanup(proc, root):
    # Playwright's driver puts Chromium in its own process group, separate from the Python worker.
    try:
        chrome = int((Path(root) / "browser.pid").read_text("ascii"))
    except (OSError, ValueError):
        chrome = 0
    if proc.poll() is None:
        _signal_group(chrome, signal.SIGTERM)
        try:
            proc.wait(timeout=.35)
        except subprocess.TimeoutExpired:
            _signal_group(proc.pid, signal.SIGTERM)
    _signal_group(chrome, signal.SIGKILL)
    _signal_group(proc.pid, signal.SIGKILL)
    proc.wait(timeout=.35)


def _exchange(proc, broker, request, result):
    """Multiplex worker requests by id. Neither the work queue nor the pipe is unbounded."""
    writing = threading.Lock()
    slots = threading.BoundedSemaphore(PARALLEL)

    def send(message):
        line = json.dumps(message, ensure_ascii=True).encode() + b"\n"
        with writing:
            proc.stdin.write(line)
            proc.stdin.flush()

    def respond(msg):
        kind, data, failure = msg["kind"], None, ""
        try:
            try:
                if kind == "document" and (msg["id"] != 1 or msg["url"] != request["url"]):
                    raise Stop("policy_denied")
                data = broker.fetch(kind, msg["url"])
            except Stop as exc:
                if kind == "document" or str(exc) not in ("media_too_large", "budget_exhausted"):
                    failure = str(exc)
            except (Unsafe, Rejected):
                failure = "policy_denied"
            except (TimeoutError, httpx.TimeoutException):
                failure = "read_timeout"
            except (OSError, ValueError, httpx.HTTPError):
                failure = "connection_error"
            if failure:
                with broker.lock:
                    broker.failure = broker.failure or failure
                data = {"stop": failure}
            send({"id": msg["id"], "payload": data})
        finally:
            slots.release()

    try:
        send({**request, "parallel": PARALLEL, "requests": MAX_REQUESTS})
        with ThreadPoolExecutor(max_workers=PARALLEL, thread_name_prefix="page-resource") as pool:
            while line := proc.stdout.readline(2 * MAX_PNG):
                msg = json.loads(line)
                if "status" in msg:
                    result.append(msg)
                    return
                if not slots.acquire(timeout=remaining(broker.end)):
                    return
                pool.submit(respond, msg)
    except (OSError, ValueError, KeyError, TypeError):
        return


def render(http, url, *, inspect, guard, screenshot=False, scroll=0, timeout_s=15, continuation=False, steps=()):
    """Run a disposable interpreter with no host secrets. All time, including shutdown, is budgeted."""
    end = time.monotonic() + min(timeout_s, MAX_SECONDS) - .9
    if type(scroll) is not int or not 0 <= scroll <= MAX_SCROLL or type(screenshot) is not bool:
        return Rendered("invalid_arguments")
    actions = [*steps, *({"scroll": 1} for _ in range(scroll))]
    if len(actions) > 6 or any(not isinstance(a, dict) or
                              ("scroll" in a and a["scroll"] not in (-1, 1)) for a in actions):
        return Rendered("invalid_arguments")
    result = []
    try:
        if not find_spec("playwright"):
            return Rendered("service_unavailable", detail="playwright_missing")
        if not WORKER.is_file():
            return Rendered("service_unavailable", detail="worker_missing")
        with _slot(), TemporaryDirectory(prefix="wx-render-") as root:
            request = {"url": http.destination(public_url(url)), "steps": actions, "screenshot": screenshot,
                       "end": end, "max_png": MAX_PNG}
            origin = urlsplit(request["url"])[:2] if continuation else None
            broker = Broker(http, end, inspect, guard, origin)
            remaining(end)
            with subprocess.Popen(
                [sys.executable, "-I", "-B", str(WORKER.resolve())], cwd=root, env=_environment(root),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
            ) as proc:
                thread = threading.Thread(target=_exchange, args=(proc, broker, request, result), daemon=True)
                try:
                    thread.start()
                    thread.join(timeout=remaining(end))
                    if not broker.failure:
                        proc.wait(timeout=remaining(end))
                finally:
                    _cleanup(proc, root)
        if broker.failure:
            return Rendered(broker.failure)
        if not result:
            return Rendered("service_unavailable", detail="worker_failed")
        msg = result[0]
        if msg["status"] != "ok":
            detail = msg.get("detail", "")
            if detail not in ("playwright_missing", "chromium_missing", "chromium_launch_failed",
                              "chromium_dependencies", "chromium_not_executable"):
                detail = ""
            return Rendered(msg["status"] if msg["status"] in (
                "blocked", "login_required", "read_timeout", "media_too_large", "empty_result",
                "browser_sandbox_denied", "stale_ref"
            ) else "service_unavailable", detail=detail)
        if not broker.document_url or msg["url"] != broker.document_url:
            return Rendered("policy_denied")
        png = b64decode(msg["png"], validate=True)
        if len(png) > MAX_PNG or bool(png) != screenshot:
            return Rendered("media_unavailable")
        guard()
        remaining(end)
        return Rendered("ok", broker.document_url, msg["title"][:180], msg["text"][:32000], png,
                        broker.continuation(msg.get("next")), tuple(msg.get("nodes", ())[:36]),
                        (*msg.get("videos", ())[:8], *broker.videos))
    except (TimeoutError, subprocess.TimeoutExpired):
        return Rendered("read_timeout")
    except Stop as exc:
        return Rendered(str(exc))
    except (Unsafe, Rejected):
        return Rendered("policy_denied")
    except (OSError, ValueError, KeyError, TypeError, ImportError):
        return Rendered("service_unavailable")
