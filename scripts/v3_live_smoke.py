"""Manual network smoke only. Never load the deployment, a model, a database or a device."""

from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import sys
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

if __name__ in {"__main__", "__mp_main__"}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx

from wechat_agent.v3 import sites
from wechat_agent.v3.contracts import digest
from wechat_agent.v3.policy.egress import public_text, redact
from wechat_agent.v3.web.http import Unsafe, public_url, remaining
from wechat_agent.v3.web.reader import PublicReader

DEFAULTS = {
    "bilibili": "https://www.bilibili.com/video/BV1GJ411x7h7",
    "xiaohongshu": "https://xhslink.com/a/g5Nb1y0DnR00",
    "douyin": "https://www.iesdouyin.com/share/video/7316465049575509298/",
    "wechat": "https://mp.weixin.qq.com/s/6Da5xaSF8ie17wxe6GOBYg",
}
REGISTRY = sites.configured(("bilibili", "xiaohongshu", "weibo", "douyin", "wechat"))
LIMIT = 24 << 20
SECONDS = 5


def targets():
    parser = argparse.ArgumentParser(description="手动检查四站公开分享，共用 5 秒。禁止传入私有链接或凭据。")
    parser.add_argument(
        "--url",
        action="append",
        default=[],
        help="按域名覆盖对应站点的公开样例，可重复",
    )
    parser.add_argument(
        "--download",
        action="store_true",
        help="完整校验视频流，单个最多 24 MiB，和正文共用 5 秒",
    )
    args = parser.parse_args()
    selected = DEFAULTS.copy()
    for raw in args.url:
        try:
            url = public_url(raw)
            adapter = REGISTRY.find(urlsplit(url).hostname)
            name = next(
                key
                for key, default in DEFAULTS.items()
                if adapter and adapter is REGISTRY.find(urlsplit(default).hostname)
            )
        except (ValueError, StopIteration):
            parser.error("只接受 B 站、小红书、抖音或微信公众号的公开页面")
        selected[name] = url
    return selected, args.download


def video_size(reader, page, end, download):
    if not download and page.video_bytes:
        return page.video_bytes, "metadata"
    route = page.media_request(page.video)
    if not route:
        raise Unsafe("egress_denied")
    if download:
        if page.video_bytes > LIMIT:
            raise Unsafe("media_too_large")
        with open(os.devnull, "wb") as sink:
            size = reader.download(
                page.video,
                sink,
                kind="video",
                max_bytes=LIMIT,
                timeout_s=remaining(end),
                route=route,
            )
        return size, "download"
    # Use the regular bound transport and close the stream before reading the body.
    with reader.http.stream(page.video, end=end, accept="video/mp4", route=route) as (
        _,
        response,
    ):
        mime = response.headers.get("content-type", "").split(";")[0].strip().lower()
        if response.status_code != 200 or mime not in (
            "video/mp4",
            "application/octet-stream",
        ):
            raise Unsafe("media_unreadable")
        size = response.headers.get("content-length", "")
        return (int(size), "content-length") if size.isdecimal() and len(size) <= 12 else (0, "unknown")


def empty(site, status):
    return {"site": site, "status": status, "title": "", "text_len": 0, "images": 0, "video_bytes": 0}


def probe(pipe, site, url, start, download):
    end = start + SECONDS
    result = empty(site, "error")
    try:
        reader = PublicReader(sites=REGISTRY, allow_media=True, allow_browser=False, allow_search=False)
        # Only the explicit manual input is a share. No model calls or live group identity.
        route = REGISTRY.request(url, event=("manual-smoke", digest(site, url), 0))
        page = reader.read(url, timeout_s=remaining(end), media=True, route=route)
        result.update(
            status=page.status,
            title=redact(public_text(page.title))[:100],
            text_len=len(page.text),
            images=len(page.images),
            video=bool(page.video),
        )
        if page.status in ("ok", "partial"):
            if site == "xiaohongshu" and page.channel != "note":
                result.update(status="note_unavailable", text_len=0)
            elif page.video:
                # Keep the extracted body even when the media host exceeds the hard deadline.
                pipe.send(dict(result, status="partial", video_status="timeout", elapsed=SECONDS))
                result["video_bytes"], result["size_source"] = video_size(reader, page, end, download)
                result["video_status"] = "ok"
    except Exception as exc:  # noqa: BLE001 - Never echo a URL, a response or a provider exception.
        reason = "timeout" if isinstance(exc, (TimeoutError, httpx.TimeoutException)) else "unavailable"
        if isinstance(exc, Unsafe) and str(exc) in {
            "media_too_large",
            "media_unreadable",
            "restricted",
            "login_required",
            "egress_denied",
            "nonpublic",
        }:
            reason = str(exc)
        if result.get("video"):
            result.update(status="partial", video_status=reason)
        else:
            result["status"] = reason
    pipe.send(dict(result, elapsed=round(monotonic() - start, 3)))
    pipe.close()


def main():
    urls, download = targets()
    ctx = multiprocessing.get_context("spawn")
    workers, timed_out = {}, set()
    start = monotonic()
    try:
        for name, url in urls.items():
            receiver, sender = ctx.Pipe(duplex=False)
            child = ctx.Process(target=probe, args=(sender, name, url, start, download))
            child.start()
            sender.close()
            workers[name] = (child, receiver)
        for child, _ in workers.values():
            child.join(timeout=max(0, start + SECONDS - monotonic()))
    finally:
        # A DNS resolver or a streaming peer may outlive a socket timeout.
        for name, (child, _) in workers.items():
            if child.is_alive():
                timed_out.add(name)
                child.kill()
        for child, _ in workers.values():
            child.join()
    failed = False
    for name, (child, receiver) in workers.items():
        result = empty(name, "timeout" if name in timed_out else "error")
        result["elapsed"] = SECONDS if name in timed_out else round(monotonic() - start, 3)
        child.close()
        with receiver:
            try:
                while receiver.poll():
                    result = receiver.recv()
            except EOFError:
                pass
        print(json.dumps(result, ensure_ascii=False))
        failed |= result["status"] not in ("ok", "partial") or result.get("video_status", "ok") != "ok"
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
