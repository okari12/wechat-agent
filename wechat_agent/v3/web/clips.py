"""Bound optional media discovery to one public, fully read page. All byte transfers stay in PublicHTTP."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from ..contracts import Rejected
from .http import PublicHTTP, Unsafe, _egress_proxy, public_url, redact, remaining

WORKER = Path(__file__).with_name("video_worker.py")
_YTDLP_FMT = (
    "bestvideo[height<=720][vcodec^=avc]+bestaudio[ext=m4a]/"
    "best[height<=720][ext=mp4]/"
    "bestvideo[height<=720]+bestaudio/best[height<=720]/best"
)


def online_enabled():
    return os.name == "posix" and os.environ.get("WECHAT_V3_YTDLP") == "1" and bool(find_spec("yt_dlp"))


def fetch_video(url, dest, *, max_bytes, max_duration, end):
    """Bounded online yt-dlp fetch for HLS/DASH/generic video sites without exposing host secrets."""
    try:
        clean_url = public_url(url)
        host = urlsplit(clean_url).hostname
        proxy = _egress_proxy(host)
        if not proxy:
            PublicHTTP().pin(clean_url, end)
    except Unsafe:
        raise Rejected("egress_denied") from None
    left = min(remaining(end), 55)
    if left < 3:
        raise TimeoutError()
    with TemporaryDirectory(prefix="wx-ytdlp-") as root:
        out_tpl = str(Path(root) / "clip.%(ext)s")
        filt = f"!is_live & !was_live & (duration <= {int(max_duration)} | !duration)" if max_duration else "!is_live & !was_live"
        cmd = [
            sys.executable, "-m", "yt_dlp",
            "--no-playlist", "--no-config", "--no-cache-dir", "--no-warnings", "--quiet",
            "--no-progress", "--socket-timeout", "10", "--retries", "1", "--fragment-retries", "2",
            "--max-filesize", str(int(max_bytes)),
            "--match-filter", filt,
            "--format", _YTDLP_FMT,
            "--merge-output-format", "mp4", "--remux-video", "mp4",
            "-o", out_tpl,
        ]
        if proxy:
            cmd += ["--proxy", proxy]
        cmd += ["--", clean_url]
        env = {"HOME": root, "TMPDIR": root, "LANG": "C.UTF-8",
               "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")}
        try:
            proc = subprocess.run(
                cmd, cwd=root, start_new_session=True, timeout=left, check=False,
                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            )
        except subprocess.TimeoutExpired:
            raise TimeoutError() from None
        files = [p for p in Path(root).iterdir() if p.is_file() and not p.is_symlink()
                 and not p.name.endswith((".part", ".ytdl", ".temp"))]
        mp4 = next((p for p in files if p.suffix.lower() == ".mp4"), files[0] if files else None)
        if mp4 is None:
            err = (proc.stderr or b"")[:2048].decode("utf-8", errors="ignore").lower()
            if any(k in err for k in ("max-filesize", "larger than", "file is larger")):
                raise Rejected("media_too_large")
            if any(k in err for k in ("does not pass filter", "is_live", "duration")):
                raise Rejected("video_duration")
            if any(k in err for k in ("sign in", "login", "cookies", "age-restricted", "private video")):
                raise Rejected("login_required")
            raise Rejected("media_unavailable")
        size = mp4.stat().st_size
        if not 16 <= size <= max_bytes:
            raise Rejected("media_too_large" if size > max_bytes else "video_invalid")
        shutil.move(str(mp4), str(dest))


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
