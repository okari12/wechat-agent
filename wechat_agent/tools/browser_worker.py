"""Standalone Playwright Chromium worker subprocess for V2 `browser` tool.

Reads one JSON request per line from stdin and writes one JSON response per line to stdout.
Blocks loopback/private/LAN/file URLs while permitting normal public browsing, clicking,
typing, scrolling, screenshots, and visible media discovery. Never bypasses CAPTCHAs.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import socket
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

VIEWPORT = {"width": 1280, "height": 800}

_SNAPSHOT_JS = r"""() => {
    const title = (document.title || "").trim().slice(0, 200);
    const body = (document.body?.innerText || "").trim();
    const article = document.querySelector("article, main, [role='main'], #js_content");
    const primary = (article && article.innerText && article.innerText.trim().length > 120)
        ? article.innerText.trim()
        : body;
    const text = primary.replace(/\n{3,}/g, "\n\n").slice(0, 4500);

    const shown = (el) => {
        if (!el || !el.getClientRects || !el.getClientRects().length) return false;
        const st = getComputedStyle(el);
        if (st.visibility === "hidden" || st.display === "none" || parseFloat(st.opacity || "1") === 0) return false;
        if (el.closest("[hidden],[aria-hidden='true']")) return false;
        const r = el.getBoundingClientRect();
        return r.width >= 4 && r.height >= 4;
    };

    const hasCaptcha = Boolean(
        document.querySelector(
            ".g-recaptcha, .h-captcha, .cf-turnstile, [data-sitekey], #challenge-form, " +
            "iframe[src*='captcha' i], iframe[src*='challenges.cloudflare.com' i]"
        )
    ) || /^(?:请先完成安全验证|请完成验证|请完成人机验证|安全验证|verify you are human|just a moment)/i.test(title);

    const els = [];
    const seenEl = new Set();
    const rawNodes = document.querySelectorAll(
        "a[href], button, input:not([type='hidden']), textarea, [role='button'], [role='link'], [role='tab'], [role='searchbox']"
    );
    for (const el of rawNodes) {
        if (els.length >= 30) break;
        if (!shown(el) || el.disabled) continue;
        const tag = el.tagName.toLowerCase();
        const isInput = tag === "input" || tag === "textarea" || el.getAttribute("role") === "searchbox";
        const isLink = tag === "a" && Boolean(el.href);
        const label = (
            el.getAttribute("aria-label")
            || el.getAttribute("placeholder")
            || el.innerText
            || el.value
            || el.title
            || el.querySelector("img[alt]")?.alt
            || ""
        ).replace(/\s+/g, " ").trim().slice(0, 80);
        if (!isInput && !label) continue;
        const href = isLink && /^https?:/.test(el.href) ? el.href.slice(0, 300) : "";
        const sig = `${tag}|${label}|${href}`;
        if (seenEl.has(sig)) continue;
        seenEl.add(sig);
        el.setAttribute("data-wx-bid", String(els.length + 1));
        els.push({
            num: els.length + 1,
            role: isInput ? "input" : (isLink ? "link" : "button"),
            text: label || (isInput ? (el.type || "input") : ""),
            href,
        });
    }

    const images = [];
    const seenImg = new Set();
    for (const img of document.querySelectorAll("img")) {
        if (images.length >= 12) break;
        const src = img.currentSrc || img.src || img.getAttribute("data-src") || "";
        if (!/^https?:/.test(src) || src.toLowerCase().endsWith(".svg") || seenImg.has(src)) continue;
        const r = img.getBoundingClientRect();
        const nw = img.naturalWidth || r.width || 0;
        const nh = img.naturalHeight || r.height || 0;
        if (nw < 140 || nh < 140) continue;
        seenImg.add(src);
        images.push({
            num: images.length + 1,
            src: src.slice(0, 1500),
            alt: (img.alt || "").replace(/\s+/g, " ").trim().slice(0, 80),
            size: `${Math.round(nw)}x${Math.round(nh)}`,
        });
    }

    const videos = [];
    const seenVid = new Set();
    for (const v of document.querySelectorAll("video, video source")) {
        const src = v.currentSrc || v.src || "";
        if (/^https?:/.test(src) && !seenVid.has(src)) {
            seenVid.add(src);
            videos.push(src.slice(0, 1500));
            if (videos.length >= 8) break;
        }
    }

    return {
        url: location.href,
        title,
        text,
        captcha: hasCaptcha,
        elements: els,
        images,
        videos,
        scroll_y: Math.round(window.scrollY || 0),
        scroll_height: Math.round(document.documentElement?.scrollHeight || 0),
    };
}"""


def _is_public_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.strip().lower()
    if host in ("localhost", "ip6-localhost") or host.endswith((".local", ".internal", ".lan", ".corp", ".intranet")):
        return False
    try:
        ip = ipaddress.ip_address(host)
        return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast)
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError:
        # Allow DNS resolution through proxy when local DNS is unavailable, unless host is obviously private.
        return True
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
        except ValueError:
            return False
    return True


def _write(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _take_screenshot(page: Any, *, full_page: bool = False) -> str:
    raw = page.screenshot(type="jpeg", quality=78, full_page=full_page, timeout=8000)
    return base64.b64encode(raw).decode("ascii")


def _snapshot(page: Any, *, with_screenshot: bool = False, full_page: bool = False) -> dict[str, Any]:
    data = page.evaluate(_SNAPSHOT_JS)
    if with_screenshot:
        try:
            data["screenshot_b64"] = _take_screenshot(page, full_page=full_page)
        except Exception:
            data["screenshot_b64"] = ""
    return data


def _route_guard(route: Any) -> None:
    url = route.request.url
    if url.startswith(("data:", "blob:", "about:")):
        route.continue_()
        return
    if not _is_public_url(url):
        route.abort("blockedbyclient")
        return
    route.continue_()


def main() -> int:
    from playwright.sync_api import sync_playwright

    exe = os.environ.get("WECHAT_BROWSER_EXECUTABLE", "").strip()
    launch_kwargs: dict[str, Any] = {
        "headless": True,
        "args": [
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--disable-extensions",
            "--no-first-run",
            "--disable-background-networking",
        ],
    }
    if exe and Path(exe).is_file():
        launch_kwargs["executable_path"] = exe

    proxy_url = (os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or "").strip()
    context_kwargs: dict[str, Any] = {
        "viewport": VIEWPORT,
        "locale": "zh-CN",
        "user_agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "ignore_https_errors": True,
    }
    if proxy_url:
        context_kwargs["proxy"] = {"server": proxy_url}
        no_proxy = (os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or "").strip()
        if no_proxy:
            context_kwargs["proxy"]["bypass"] = no_proxy

    with sync_playwright() as pw:
        browser = pw.chromium.launch(**launch_kwargs)
        context = browser.new_context(**context_kwargs)
        page = context.new_page()
        page.set_default_timeout(15_000)
        page.route("**/*", _route_guard)
        _write({"ok": True, "ready": True})

        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
                action = str(req.get("action") or "").strip().lower()
                want_shot = bool(req.get("screenshot", False))
                timeout_ms = max(3000, min(25_000, int(req.get("timeout_ms") or 16_000)))

                if action == "close":
                    _write({"ok": True, "closed": True})
                    break
                if action == "open":
                    url = str(req.get("url") or "").strip()
                    if not _is_public_url(url):
                        _write({"ok": False, "error": "blocked_non_public_url"})
                        continue
                    page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                    try:
                        page.wait_for_timeout(700)
                    except Exception:
                        pass
                    _write({"ok": True, "data": _snapshot(page, with_screenshot=want_shot)})
                elif action == "click":
                    num = int(req.get("element") or 0)
                    loc = page.locator(f"[data-wx-bid='{num}']").first
                    if loc.count() == 0:
                        _write({"ok": False, "error": f"element_not_found:{num}"})
                        continue
                    try:
                        loc.evaluate("el => { if (el.target === '_blank') el.removeAttribute('target'); }")
                    except Exception:
                        pass
                    loc.click(timeout=min(8000, timeout_ms))
                    try:
                        page.wait_for_load_state("domcontentloaded", timeout=6000)
                    except Exception:
                        pass
                    try:
                        page.wait_for_timeout(600)
                    except Exception:
                        pass
                    _write({"ok": True, "data": _snapshot(page, with_screenshot=want_shot)})
                elif action == "type":
                    num = int(req.get("element") or 0)
                    text = str(req.get("text") or "")
                    submit = bool(req.get("submit", False))
                    loc = page.locator(f"[data-wx-bid='{num}']").first
                    if loc.count() == 0:
                        _write({"ok": False, "error": f"element_not_found:{num}"})
                        continue
                    loc.click(timeout=min(5000, timeout_ms))
                    loc.fill(text, timeout=min(5000, timeout_ms))
                    if submit:
                        loc.press("Enter", timeout=min(5000, timeout_ms))
                        try:
                            page.wait_for_load_state("domcontentloaded", timeout=6000)
                        except Exception:
                            pass
                        try:
                            page.wait_for_timeout(700)
                        except Exception:
                            pass
                    _write({"ok": True, "data": _snapshot(page, with_screenshot=want_shot)})
                elif action == "scroll":
                    direction = str(req.get("direction") or "down").strip().lower()
                    amount = max(200, min(3000, int(req.get("amount") or 700)))
                    delta = -amount if direction == "up" else amount
                    page.evaluate("(dy) => window.scrollBy(0, dy)", delta)
                    try:
                        page.wait_for_timeout(450)
                    except Exception:
                        pass
                    _write({"ok": True, "data": _snapshot(page, with_screenshot=want_shot)})
                elif action == "back":
                    page.go_back(wait_until="domcontentloaded", timeout=min(10_000, timeout_ms))
                    try:
                        page.wait_for_timeout(500)
                    except Exception:
                        pass
                    _write({"ok": True, "data": _snapshot(page, with_screenshot=want_shot)})
                elif action == "screenshot":
                    full_page = bool(req.get("full_page", False))
                    _write({"ok": True, "data": _snapshot(page, with_screenshot=True, full_page=full_page)})
                else:
                    _write({"ok": False, "error": f"unknown_action:{action}"})
            except Exception as exc:
                _write({"ok": False, "error": f"browser_error:{type(exc).__name__}:{str(exc)[:200]}"})

        try:
            context.close()
            browser.close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
