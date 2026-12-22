"""Bound optional media discovery to one public, fully read page. All byte transfers stay in PublicHTTP."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

from .http import redact

WORKER = Path(__file__).with_name("video_worker.py")


def embedded(url, html, end):
    left = min(end - time.monotonic(), 3)
    if (os.name != "posix" or left < .5 or len(html) > 2 << 20
            or os.environ.get("WECHAT_V3_YTDLP") != "1" or not find_spec("yt_dlp")):
        return ()
    raw = html.encode("utf-8")
    if len(raw) > 2 << 20:
        return ()
    try:
        with TemporaryDirectory(prefix="wx-embed-") as root:
            output = subprocess.run(
                [sys.executable, "-I", "-B", str(WORKER.resolve())], cwd=root, start_new_session=True,
                input=redact(url).encode() + b"\n" + raw, timeout=left, check=True,
                env={"HOME": root, "TMPDIR": root, "LANG": "C.UTF-8", "PATH": "/usr/bin:/bin"},
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            ).stdout
        urls = json.loads(output) if len(output) <= 64 << 10 else None
        if isinstance(urls, list) and len(urls) <= 5 and all(isinstance(u, str) and len(u) <= 2048 for u in urls):
            return urls
    except (ValueError, OSError, subprocess.SubprocessError):
        pass
    return ()


def discover(reader, page, html, end, *, browser, guard):
    """Prefer the page's own media. An interstitial stops all further discovery."""
    from dataclasses import replace

    if page.video or page.status not in {"ok", "partial", "unreadable"} or page.truncated:
        return page
    guard()
    candidate = reader.with_videos(page, embedded(page.url, html, end))
    if candidate.video or not browser or not reader.allow_browser or (left := end - time.monotonic()) < 1:
        return candidate
    view = reader.browse(page.url, timeout_s=left, guard=guard)
    if view.status in {"login_required", "blocked", "policy_denied"}:
        status = "login_required" if view.status == "login_required" else "restricted"
        return type(page)(status, page.url, safe_code="login_required" if status == "login_required" else "access_wall")
    if view.status != "ok":
        return replace(page, video_gap=view.status)
    rendered = replace(page, url=view.url, title=view.title or page.title, text=view.text or page.text,
                       channel="browser", status="partial")
    return reader.with_videos(rendered, view.videos)
