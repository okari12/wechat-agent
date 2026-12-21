"""Disposable offline page. No SDK imports or browser launches in the service process."""

from __future__ import annotations

import json
import os
import shlex
import sys
import time
from base64 import b64decode, b64encode
from contextlib import ExitStack
from pathlib import Path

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
# Read only public, visible content. Never click, type, solve, or wait for a challenge to disappear.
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
    return {status:"ok", next, title:title.slice(0,180), text:body};
}"""


def _read():
    return json.loads(sys.stdin.buffer.readline(4 << 20))


def _write(msg):
    sys.stdout.buffer.write(json.dumps(msg).encode() + b"\n")
    sys.stdout.buffer.flush()


def _get(kind, url):
    _write({"kind": kind, "url": url})
    return _read()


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


def _run(pw, job, stack):
    binary = os.environ.get("WECHAT_V3_CHROMIUM") or pw.chromium.executable_path
    if not Path(binary).is_file() or not os.access(binary, os.X_OK):
        return {"status": "service_unavailable"}
    document = _get("document", job["url"])
    if not document or document.get("stop"):
        return {"status": "blocked"}
    url = document["url"]
    browser = pw.chromium.launch(
        headless=True, chromium_sandbox=True, executable_path=_launcher(binary),
        args=FLAGS, timeout=_timeout(job), proxy={"server": "http://disabled.invalid:9", "bypass": "<-loopback>"},
    )
    stack.callback(browser.close)
    context = browser.new_context(
        viewport=VIEW, screen=VIEW, device_scale_factor=1, offline=True, java_script_enabled=True,
        service_workers="block", accept_downloads=False, permissions=[], reduced_motion="reduce",
    )
    stack.callback(context.close)
    page = context.new_page()
    failure = ""
    initial = True

    def route_request(route):
        nonlocal failure, initial
        request = route.request
        if failure or request.method != "GET" or request.frame != page.main_frame:
            failure = "blocked"
            route.abort()
            return
        if request.is_navigation_request():
            if not initial or request.resource_type != "document":
                failure = "blocked"
                route.abort()
                return
            initial = False
            payload = document
        else:
            payload = _get(request.resource_type, request.url)
        if not payload or payload.get("stop"):
            if payload:
                failure = "blocked"
            route.abort()
            return
        route.fulfill(status=200, headers=HEADERS, content_type=payload["mime"],
                      body=b64decode(payload["data"], validate=True))

    def deny(*_):
        nonlocal failure
        failure = "blocked"

    def stop_dialog(dialog):
        deny()
        dialog.dismiss()

    context.route("**/*", route_request)
    context.route_web_socket("**/*", lambda ws: ws.close())
    context.on("page", deny)
    page.on("download", deny)
    page.on("dialog", stop_dialog)
    page.goto(url, wait_until="domcontentloaded", timeout=_timeout(job))
    if initial or failure:
        return {"status": "blocked"}
    snapshot = page.evaluate(SNAPSHOT)
    if snapshot["status"] != "ok":
        return snapshot
    # One bounded paint interval per screen, including the first screen. Never poll a gate.
    for step in range(job["scroll"] + 1):
        if step:
            page.evaluate("() => window.scrollBy(0, window.innerHeight)")
        page.wait_for_timeout(min(160, _timeout(job)))
        if failure:
            return {"status": "blocked"}
        snapshot = page.evaluate(SNAPSHOT)
        if snapshot["status"] != "ok":
            return snapshot
    png = b""
    if job["screenshot"]:
        png = page.screenshot(type="png", full_page=False, animations="disabled", timeout=_timeout(job))
        if len(png) > job["max_png"]:
            return {"status": "media_too_large"}
        snapshot = page.evaluate(SNAPSHOT)
    if failure or snapshot["status"] != "ok":
        return {"status": failure or snapshot["status"]}
    if not png and not snapshot["text"]:
        return {"status": "empty_result"}
    return dict(snapshot, url=url, png=b64encode(png).decode("ascii"))


def main():
    try:
        from playwright.sync_api import Error, sync_playwright
        from playwright.sync_api import TimeoutError as BrowserTimeout
    except ImportError:
        return {"status": "service_unavailable"}
    try:
        job = _read()
        with sync_playwright() as pw, ExitStack() as stack:
            return _run(pw, job, stack)
    except (BrowserTimeout, TimeoutError):
        return {"status": "read_timeout"}
    except (OSError, ValueError, Error):
        return {"status": "service_unavailable"}


if __name__ == "__main__":
    _write(main())
