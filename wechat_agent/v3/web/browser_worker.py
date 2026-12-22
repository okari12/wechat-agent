"""Disposable offline page. No SDK imports or browser launches in the service process."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import sys
import time
from base64 import b64decode, b64encode
from contextlib import AsyncExitStack
from pathlib import Path
from urllib.parse import urlsplit

VIEW = {"width": 1024, "height": 768}
HEADERS = {
    "Content-Security-Policy": (
        "sandbox allow-scripts allow-same-origin; default-src 'none'; object-src 'none'; "
        "script-src 'unsafe-inline' http: https:; style-src 'unsafe-inline' http: https:; "
        "img-src http: https: data:; font-src http: https:; connect-src http: https:; "
        "frame-src 'none'; worker-src 'none'; form-action 'none'; base-uri 'self'; media-src 'none'"
    ),
    "Permissions-Policy": "geolocation=(), camera=(), microphone=(), clipboard-read=(), clipboard-write=(), display-capture=()",
    "Referrer-Policy": "no-referrer",
    "X-DNS-Prefetch-Control": "off",
}
FLAGS = [
    "--disable-background-networking", "--disable-quic", "--disable-gpu", "--disable-extensions",
    "--disable-sync", "--disable-dev-shm-usage", "--disable-breakpad", "--disable-crash-reporter",
    "--disable-component-update", "--disable-default-apps", "--renderer-process-limit=1",
    "--js-flags=--max-old-space-size=96", "--host-resolver-rules=MAP * ~NOTFOUND",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp", "--disable-features=WebTransport,MediaRouter",
]
# Read-only controls. Never interact with a gate, type into forms or wait for a gate to go away.
SNAPSHOT = """() => {
    const visible = document.body?.innerText || "";
    const title = document.title || "";
    const screen = title + "\\n" + visible.slice(0,32000);
    const shown = e => !!e?.getClientRects().length && getComputedStyle(e).visibility !== "hidden" &&
        !e.closest('[hidden],[aria-hidden=true]');
    const has = selectors => Array.from(document.querySelectorAll(selectors)).some(shown);
    const article = document.querySelector("#js_content,article,main,[role=main]");
    const body = (shown(article) && article.innerText || visible).trim().slice(0,32000);
    const short = body.replace(/\\s+/g, " ").length < (shown(article) ? 32 : 400);
    const login = /请.{0,5}登[录陆]|登[录陆](?:后|即可|查看更多)|需要登录|(?:sign|log) in (?:to|for)|login required/i;
    if ((short && (has('input[type=password],form[action*="login" i]') || login.test(screen))) ||
        body.search(login) === 0) return {status: "login_required"};
    const gate = /^(?:请先完成安全验证|请完成验证|请完成人机验证|环境异常，请去验证|verify you are human|checking your browser)/i;
    if (has('.g-recaptcha,.h-captcha,.cf-turnstile,[data-sitekey],#challenge-form,' +
        'iframe[src*="captcha" i],iframe[src*="challenges.cloudflare.com" i]') ||
        /^(?:微信|公众号|系统)?(?:安全验证|访问异常)$/.test(title.trim()) ||
        gate.test(visible.trim()) || gate.test(body) ||
        (short && /安全验证|访问异常|人机验证|请完成验证|点击验证|去验证|访问过于频繁|captcha|cloudflare turnstile|verify you are human|access denied|checking your browser/i.test(screen)))
        return {status: "blocked"};
    const links = document.querySelectorAll('a[rel~="next" i][href],link[rel~="next" i][href]');
    const urls = links.length <= 8 ? [...new Set(Array.from(links, el => el.href))] : [];
    const next = urls.length === 1 && urls[0]?.length <= 1024 ? urls[0] : "";
    const media = [...document.querySelectorAll("video, video source")].slice(0,12)
        .flatMap(el => [el.currentSrc, el.src]).filter(u => u && u.length <= 2048 && /^https?:/.test(u));
    return {status:"ok", next, title:title.slice(0,180), text:body, videos: [...new Set(media)]};
}"""


# One bounded projection for both the snapshot and a subsequent checked click. The page
# cannot supply a selector, script, accessibility ID or object handle to the host.
_CONTROLS = r"""(index) => {
    const nodes = document.querySelectorAll("a[href],button,[role=button],[role=tab],[role=link],h1,h2,h3,[role=heading]");
    const rows = [];
    for (let i=0; i<Math.min(512,nodes.length) && rows.length<36; i++) {
        const e=nodes[i];
        if (e.closest('[hidden],[inert],[aria-hidden=true],[aria-disabled=true],form,[contenteditable]') ||
            !e.getClientRects().length || getComputedStyle(e).visibility !== "visible" ||
            e.disabled || e.form || e.hasAttribute("download")) continue;
        const link = e.matches("a[href]");
        const role = link ? "link" : e.matches("h1,h2,h3,[role=heading]") ? "heading" :
            e.matches("[role=tab]") ? "tab" : "button";
        const name = (e.getAttribute("aria-label") || e.innerText || e.title ||
            e.querySelector("img[alt]")?.alt || "").trim().replace(/\s+/g," ").slice(0,100);
        if (!name || (link && (!/^https?:/.test(e.href) || e.href.length>2048))) continue;
        if (rows.length === index) return e;
        rows.push({role, name, href:link?e.href:"", level:role==="heading"?Number(e.tagName[1])||1:0});
    }
    return index===-1 ? rows : null;
}"""


async def _view(page):
    data = await page.evaluate(SNAPSHOT)
    if data["status"] == "ok":
        data["nodes"] = await page.evaluate(_CONTROLS, -1)
    return data


async def _click(page, step, job, snapshot):
    index = step["index"]
    nodes = snapshot["nodes"]
    if not 0 <= index < len(nodes) or nodes[index] != step["node"]:
        return False
    node = nodes[index]
    if node["role"] not in ("button", "tab") or node["href"]:
        return False
    element = (await page.evaluate_handle(_CONTROLS, index)).as_element()
    if not element:
        return False
    try:
        # Bind the element itself. Never reselect by text or click by cached coordinates.
        check = await _view(page)
        if check != snapshot or not await element.is_visible() or not await element.is_enabled():
            return False
        await element.click(timeout=min(1500, _timeout(job)))
        return True
    finally:
        await element.dispose()


def _write(msg):
    sys.stdout.buffer.write(json.dumps(msg).encode() + b"\n")
    sys.stdout.buffer.flush()


class Channel:
    """The parent alone performs HTTP. Deliver out-of-order replies to their own Playwright routes."""

    def __init__(self, job):
        self.slots = asyncio.Semaphore(job["parallel"])
        self.limit = job["requests"]
        self.pending = {}
        self.number = 0

    async def receive(self, reader):
        try:
            while line := await reader.readline():
                packet = json.loads(line)
                future = self.pending.get(packet["id"])
                if future and not future.done():
                    future.set_result(packet["payload"])
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.cancel()

    async def get(self, kind, url):
        if self.number >= self.limit:
            return None
        self.number += 1
        number = self.number
        async with self.slots:
            future = self.pending[number] = asyncio.get_running_loop().create_future()
            try:
                _write({"id": number, "kind": kind, "url": url})
                return await future
            finally:
                del self.pending[number]


def _optional(request, origin, screenshot):
    kind = request.resource_type
    if kind in ("font", "ping", "other") or (kind == "image" and not screenshot):
        return True
    target = urlsplit(request.url)
    if target.hostname == origin or kind not in ("script", "image", "xhr", "fetch"):
        return False
    labels = set((target.hostname or "").split("."))
    return bool(labels & {"ads", "analytics", "stats", "tracking", "metrics", "adservice", "beacon"}
                or target.path.rsplit("/", 1)[-1] == "collect" or target.path.startswith("/beacon."))


def _launcher(binary):
    # Record the process-group leader before exec, including on a launch hang.
    path = Path.cwd() / "start-browser"
    pid = shlex.quote(str(Path.cwd() / "browser.pid"))
    path.write_text(f'#!/bin/sh\necho "$$" > {pid}\nexec {shlex.quote(binary)} "$@"\n', encoding="utf-8")
    path.chmod(0o700)
    return str(path)


def _timeout(job):
    left = int((job["end"] - time.monotonic()) * 1000)
    if left < 1:
        raise TimeoutError
    return left


async def _run(pw, job, stack, channel):
    binary = os.environ.get("WECHAT_V3_CHROMIUM") or pw.chromium.executable_path
    if not Path(binary).is_file() or not os.access(binary, os.X_OK):
        return {"status": "service_unavailable", "detail": "chromium_missing"}
    document = await channel.get("document", job["url"])
    if not document or document.get("stop"):
        return {"status": "blocked"}
    url = document["url"]
    browser = await pw.chromium.launch(
        headless=True, chromium_sandbox=True, executable_path=_launcher(binary),
        args=FLAGS, timeout=_timeout(job), proxy={"server": "http://disabled.invalid:9", "bypass": "<-loopback>"},
    )
    stack.push_async_callback(browser.close)
    context = await browser.new_context(
        viewport=VIEW, screen=VIEW, device_scale_factor=1, offline=True, java_script_enabled=True,
        service_workers="block", accept_downloads=False, permissions=[], reduced_motion="reduce",
    )
    stack.push_async_callback(context.close)
    page = await context.new_page()
    failure = ""
    initial = True

    async def route_request(route):
        nonlocal failure, initial
        request = route.request
        if not request.is_navigation_request() and _optional(request, urlsplit(url).hostname, job["screenshot"]):
            await route.abort()
            return
        if failure or request.method != "GET" or request.frame != page.main_frame:
            failure = "blocked"
            await route.abort()
            return
        if request.is_navigation_request():
            if not initial or request.resource_type != "document":
                failure = "blocked"
                await route.abort()
                return
            initial = False
            payload = document
        else:
            payload = await channel.get(request.resource_type, request.url)
        if not payload or payload.get("stop"):
            if payload:
                failure = "blocked"
            await route.abort()
            return
        await route.fulfill(status=200, headers=HEADERS, content_type=payload["mime"],
                      body=b64decode(payload["data"], validate=True))

    def deny(*_):
        nonlocal failure
        failure = "blocked"

    async def stop_dialog(dialog):
        deny()
        await dialog.dismiss()

    async def close_socket(ws):
        await ws.close()

    await context.route("**/*", route_request)
    await context.route_web_socket("**/*", close_socket)
    context.on("page", deny)
    page.on("download", deny)
    page.on("dialog", stop_dialog)
    await page.goto(url, wait_until="domcontentloaded", timeout=_timeout(job))
    if initial or failure:
        return {"status": "blocked"}
    snapshot = await _view(page)
    # Recreate this revision's read-only view without persisting browser state between calls.
    for step in [None, *job.get("steps", ())]:
        if failure or snapshot["status"] != "ok":
            return {"status": failure or snapshot["status"]}
        if step and "scroll" in step:
            await page.evaluate("n => window.scrollBy(0, n * window.innerHeight)", step["scroll"])
        elif step and not await _click(page, step, job, snapshot):
            return {"status": "stale_ref"}
        await page.wait_for_timeout(min(160, _timeout(job)))
        if failure:
            return {"status": "blocked"}
        snapshot = await _view(page)
    if snapshot["status"] != "ok":
        return snapshot
    png = b""
    if job["screenshot"]:
        png = await page.screenshot(type="png", full_page=False, animations="disabled", timeout=_timeout(job))
        if len(png) > job["max_png"]:
            return {"status": "media_too_large"}
        snapshot = await _view(page)
    if failure or snapshot["status"] != "ok":
        return {"status": failure or snapshot["status"]}
    if not png and not any(snapshot[k] for k in ("text", "nodes", "videos")):
        return {"status": "empty_result"}
    return dict(snapshot, url=url, png=b64encode(png).decode("ascii"))


def _failure(exc):
    # Discard the original exception, which can contain full URLs, browser paths and environment.
    message = str(exc).casefold()
    if any(part in message for part in ("sandboxing failed", "no usable sandbox", "failed to move to new namespace", "user namespace", "sandbox_host_linux", "without --no-sandbox")):
        return {"status": "browser_sandbox_denied"}
    detail = "chromium_launch_failed"
    if "shared libraries" in message or "missing dependencies" in message:
        detail = "chromium_dependencies"
    elif "eacces" in message or "permission denied" in message:
        detail = "chromium_not_executable"
    return {"status": "service_unavailable", "detail": detail}


async def main():
    try:
        from playwright.async_api import Error, async_playwright
        from playwright.async_api import TimeoutError as BrowserTimeout
    except ImportError:
        return {"status": "service_unavailable", "detail": "playwright_missing"}
    try:
        reader = asyncio.StreamReader(limit=4 << 20)
        transport, _ = await asyncio.get_running_loop().connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
        )
        job = json.loads(await reader.readline())
        channel = Channel(job)
        receiver = asyncio.create_task(channel.receive(reader))
        try:
            async with async_playwright() as pw, AsyncExitStack() as stack:
                return await _run(pw, job, stack, channel)
        finally:
            receiver.cancel()
            await asyncio.gather(receiver, return_exceptions=True)
            transport.close()
    except (BrowserTimeout, TimeoutError):
        return {"status": "read_timeout"}
    except (OSError, ValueError, Error) as exc:
        return _failure(exc)


if __name__ == "__main__":
    _write(asyncio.run(main()))
