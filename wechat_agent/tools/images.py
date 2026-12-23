"""Visual image search and direct original-image sending for V2.

Uses local SearXNG image search (`categories=images`), builds a crisp numbered contact
sheet for the model's native vision to inspect, and lets `send_images` dispatch selected
verified original images through V2's existing outbound media pipeline.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import math
import os
import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from wechat_agent.core.tools import ToolContext, ToolRegistry, ToolSpec
from wechat_agent.types import OutboundItem, ToolResult

_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
_MAX_CANDIDATES = 12
_MAX_SEND_PER_TURN = 18
_MAX_IMAGE_BYTES = 10 * 1024 * 1024
_MIN_EDGE_PX = 120
_CANDIDATE_TTL_S = 1800.0
_CACHE_LOCK = threading.Lock()


@dataclass(frozen=True)
class _SavedCandidate:
    image_id: str
    index: int
    filename: str
    title: str
    source_url: str
    sha256: str
    width: int
    height: int
    saved_at: float


# Per-scope in-memory candidate & recently-sent dedup stores (30-min TTL).
_SCOPE_CANDIDATES: dict[str, dict[str, _SavedCandidate]] = {}
_SCOPE_LATEST: dict[str, list[_SavedCandidate]] = {}
_SCOPE_SENT_KEYS: dict[str, dict[str, float]] = {}


def _is_public_image_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.strip().lower()
    if host in ("localhost", "ip6-localhost") or host.endswith((".local", ".internal", ".lan")):
        return False
    try:
        ip = ipaddress.ip_address(host)
        return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast)
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
        except ValueError:
            return False
    return True


def _make_http_client(**kwargs: Any) -> httpx.Client:
    return httpx.Client(**kwargs)


def _searxng_image_candidates(
    query: str, *, base_url: str, limit: int = 18, timeout_s: float = 8.0
) -> tuple[list[dict[str, str]], str]:
    try:
        with _make_http_client(timeout=timeout_s, trust_env=False) as client:
            resp = client.get(
                base_url.rstrip("/") + "/search",
                params={"q": query, "categories": "images", "format": "json"},
                headers={"Accept": "application/json", "User-Agent": _UA},
            )
    except Exception as exc:
        return [], f"searxng_image_error:{type(exc).__name__}"
    if resp.status_code != 200:
        return [], f"searxng_image_http_{resp.status_code}"
    try:
        raw_results = resp.json().get("results") or []
    except Exception:
        return [], "searxng_image_parse_error"

    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for row in raw_results:
        if not isinstance(row, dict):
            continue
        img_url = str(row.get("img_src") or "").strip()
        thumb_url = str(row.get("thumbnail_src") or "").strip()
        page_url = str(row.get("url") or "").strip()
        title = " ".join(str(row.get("title") or "").split()).strip()[:120]
        primary = img_url or thumb_url
        if not primary or primary in seen or primary.lower().endswith(".svg"):
            continue
        if not primary.startswith(("http://", "https://")):
            continue
        seen.add(primary)
        out.append({"img_src": img_url, "thumbnail_src": thumb_url, "url": page_url, "title": title})
        if len(out) >= limit:
            break
    return (out, "") if out else ([], "no_images_found")


def _download_valid_image(item: dict[str, str], *, timeout_s: float = 7.0) -> tuple[bytes, str, int, int, str] | None:
    urls = [u for u in (item.get("img_src"), item.get("thumbnail_src")) if u and _is_public_image_url(u)]
    referer = item.get("url") or ""
    headers = {"User-Agent": _UA, "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"}
    if referer.startswith(("http://", "https://")):
        headers["Referer"] = referer
    for url in urls:
        try:
            with _make_http_client(timeout=timeout_s, follow_redirects=True) as client:
                with client.stream("GET", url, headers=headers) as resp:
                    if resp.status_code != 200:
                        continue
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in resp.iter_bytes():
                        total += len(chunk)
                        if total > _MAX_IMAGE_BYTES:
                            chunks = []
                            break
                        chunks.append(chunk)
                    if not chunks:
                        continue
                    raw = b"".join(chunks)
            from PIL import Image, ImageOps

            with Image.open(BytesIO(raw)) as img:
                fmt = (img.format or "JPEG").upper()
                if fmt not in ("JPEG", "PNG", "WEBP", "GIF"):
                    continue
                img = ImageOps.exif_transpose(img)
                w, h = img.size
                if w < _MIN_EDGE_PX or h < _MIN_EDGE_PX:
                    continue
                # Normalize animated GIF / weird formats to clean JPEG/PNG so WeChat renders reliably.
                if fmt in ("WEBP", "GIF"):
                    buf = BytesIO()
                    img.convert("RGB").save(buf, format="JPEG", quality=92)
                    return buf.getvalue(), "jpg", w, h, url
                ext = "png" if fmt == "PNG" else "jpg"
                return raw, ext, w, h, url
        except Exception:
            continue
    return None


def _build_numbered_contact_sheet(frames: list[tuple[int, bytes]]) -> dict[str, Any]:
    from PIL import Image, ImageDraw, ImageOps

    cols = 4 if len(frames) > 9 else min(3, max(1, math.ceil(math.sqrt(len(frames)))))
    rows = math.ceil(len(frames) / cols)
    cell = 360 if cols == 4 else (440 if len(frames) > 1 else 960)
    sheet = Image.new("RGB", (cols * cell, rows * cell), (245, 245, 245))
    draw = ImageDraw.Draw(sheet)

    for idx, (num, raw) in enumerate(frames):
        col = idx % cols
        row = idx // cols
        x0, y0 = col * cell, row * cell
        with Image.open(BytesIO(raw)) as src:
            img = ImageOps.exif_transpose(src).convert("RGB")
            img.thumbnail((cell - 12, cell - 12))
            ox = x0 + (cell - img.width) // 2
            oy = y0 + (cell - img.height) // 2
            sheet.paste(img, (ox, oy))
        draw.rectangle([x0 + 4, y0 + 4, x0 + 58, y0 + 44], fill=(20, 20, 20))
        draw.text((x0 + 16, y0 + 14), str(num), fill=(255, 255, 255))

    out = BytesIO()
    sheet.save(out, format="JPEG", quality=84)
    b64 = base64.b64encode(out.getvalue()).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}


def _prune_cache(scope_id: str, now: float) -> None:
    bucket = _SCOPE_CANDIDATES.get(scope_id)
    if bucket:
        expired = [k for k, v in bucket.items() if now - v.saved_at > _CANDIDATE_TTL_S]
        for k in expired:
            bucket.pop(k, None)
    latest = _SCOPE_LATEST.get(scope_id)
    if latest:
        _SCOPE_LATEST[scope_id] = [c for c in latest if now - c.saved_at <= _CANDIDATE_TTL_S]
    sent = _SCOPE_SENT_KEYS.get(scope_id)
    if sent:
        expired_s = [k for k, ts in sent.items() if now - ts > _CANDIDATE_TTL_S]
        for k in expired_s:
            sent.pop(k, None)


def _h_search_images(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    query = str(args.get("query") or ctx.raw_args or "").strip()
    if not query:
        return ToolResult(ok=False, error="empty_query", display_text="用法：/搜图 <关键词>", llm_summary="缺少搜图关键词")

    base_url = (
        (getattr(ctx.config, "searxng_url", None) if ctx.config is not None else None)
        or os.getenv("SEARXNG_URL", "")
    ).strip()
    if not base_url:
        msg = "未配置 SEARXNG_URL，暂不可用搜图功能。"
        return ToolResult(ok=False, error="searxng_not_configured", display_text=msg, llm_summary=msg)

    media_dir = ctx.config.media_dir if ctx.config is not None else None
    if media_dir is None:
        msg = "媒体目录未就绪，无法保存候选图片。"
        return ToolResult(ok=False, error="media_dir_unavailable", display_text=msg, llm_summary=msg)
    media_dir.mkdir(parents=True, exist_ok=True)

    try:
        want = int(args.get("count") or 6)
    except (TypeError, ValueError):
        want = 6
    want = max(1, min(_MAX_CANDIDATES, want))

    now_ts = time.time()
    with _CACHE_LOCK:
        _prune_cache(ctx.scope.scope_id, now_ts)
        recent_sent = set((_SCOPE_SENT_KEYS.get(ctx.scope.scope_id) or {}).keys())

    now_m = time.monotonic()
    deadline = float(getattr(ctx, "deadline_monotonic", 0.0) or 0.0)
    search_timeout = 8.0 if deadline <= 0 else max(2.0, min(8.0, deadline - now_m - 6.0))
    candidates, err = _searxng_image_candidates(query, base_url=base_url, limit=max(want * 3, 24), timeout_s=search_timeout)
    if not candidates:
        msg = f"没搜到关于「{query}」的可用图片（{err}），可以换个关键词再搜一次。"
        return ToolResult(ok=False, error=err or "no_images_found", display_text=msg, llm_summary=msg)

    fresh_candidates = [
        item for item in candidates
        if (item.get("img_src") or item.get("thumbnail_src")) not in recent_sent
    ] or candidates

    dl_timeout = 7.0 if deadline <= 0 else max(2.0, min(7.0, deadline - time.monotonic() - 5.0))
    downloaded: list[tuple[dict[str, str], bytes, str, int, int, str, str]] = []
    seen_hashes: set[str] = set()
    with ThreadPoolExecutor(max_workers=min(6, len(fresh_candidates))) as pool:
        futs = [(item, pool.submit(_download_valid_image, item, timeout_s=dl_timeout)) for item in fresh_candidates]
        for item, fut in futs:
            try:
                res = fut.result()
            except Exception:
                continue
            if res is None:
                continue
            raw, ext, w, h, src_url = res
            digest = hashlib.sha256(raw).hexdigest()
            if digest in seen_hashes or digest in recent_sent or src_url in recent_sent:
                continue
            seen_hashes.add(digest)
            downloaded.append((item, raw, ext, w, h, src_url, digest))
            if len(downloaded) >= want:
                break

    if not downloaded:
        msg = f"搜到的图片均已发过或无法下载，请换一组不同的简洁关键词再搜「{query}」。"
        return ToolResult(ok=False, error="image_download_failed", display_text=msg, llm_summary=msg)

    now = time.time()
    saved: list[_SavedCandidate] = []
    frames: list[tuple[int, bytes]] = []
    for idx, (item, raw, ext, w, h, src_url, digest) in enumerate(downloaded, 1):
        img_id = f"img_{uuid.uuid4().hex[:8]}"
        filename = f"imgsearch_{img_id}.{ext}"
        (media_dir / filename).write_bytes(raw)
        saved.append(
            _SavedCandidate(
                image_id=img_id,
                index=idx,
                filename=filename,
                title=item.get("title") or "",
                source_url=src_url,
                sha256=digest,
                width=w,
                height=h,
                saved_at=now,
            )
        )
        frames.append((idx, raw))

    with _CACHE_LOCK:
        _prune_cache(ctx.scope.scope_id, now)
        bucket = _SCOPE_CANDIDATES.setdefault(ctx.scope.scope_id, {})
        for c in saved:
            bucket[c.image_id] = c
        _SCOPE_LATEST[ctx.scope.scope_id] = list(saved)

    sheet = _build_numbered_contact_sheet(frames)
    meta = [
        {"num": c.index, "id": c.image_id, "title": c.title, "size": f"{c.width}x{c.height}"}
        for c in saved
    ]
    summary = (
        f"已搜到 {len(saved)} 张未重复的关于「{query}」的候选原图（见附带编号拼图 1~{len(saved)}）。"
        "用户未指定数量时挑 1~4 张最合适的发；用户明确要求多张时可尽量多挑合适的发，"
        "若数量仍不够可换不同关键词再搜 1~2 轮累加发送（单轮总计上限约 18 张）。"
    )
    return ToolResult(
        ok=True,
        data={"query": query, "count": len(saved), "candidates": meta},
        display_text=f"🖼️ 已找到 {len(saved)} 张关于「{query}」的候选图。",
        llm_summary=summary,
        llm_images=(sheet,),
        llm_image_note=(
            f"这是「{query}」的搜图预览拼图（左上角标号 1~{len(saved)}，已过滤本群刚发过的重复图）。"
            "看清画面后直接调用 send_images(ids=[编号或id]) 发送；用户要多张且本批不够时，发完本批可换不同简洁关键词再搜一轮补齐。"
        ),
    )


def _h_send_images(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    raw_ids = args.get("ids")
    if isinstance(raw_ids, (str, int)):
        raw_ids = [raw_ids]
    if not isinstance(raw_ids, list) or not raw_ids:
        return ToolResult(
            ok=False,
            error="missing_ids",
            display_text="未指定要发送的图片编号。",
            llm_summary="请传入 ids 列表（如 [1] 或 ['img_xxxx']）。",
        )

    media_dir = ctx.config.media_dir if ctx.config is not None else None
    if media_dir is None:
        return ToolResult(ok=False, error="media_dir_unavailable", display_text="媒体目录未就绪。", llm_summary="媒体目录未就绪。")

    already_queued = sum(1 for m in (ctx.pending_media or ()) if m.kind == "image")
    room = max(0, _MAX_SEND_PER_TURN - already_queued)
    if room == 0:
        msg = f"本轮已暂存满 {_MAX_SEND_PER_TURN} 张原图（达到微信单轮合并转发稳定上限），直接回复收尾即可。"
        return ToolResult(ok=True, data={"sent": [], "count": 0, "limit_reached": True}, display_text=msg, llm_summary=msg)

    now = time.time()
    chosen: list[_SavedCandidate] = []
    seen_files: set[str] = {m.media_file for m in (ctx.pending_media or ()) if m.media_file}
    with _CACHE_LOCK:
        _prune_cache(ctx.scope.scope_id, now)
        bucket = _SCOPE_CANDIDATES.get(ctx.scope.scope_id) or {}
        latest = _SCOPE_LATEST.get(ctx.scope.scope_id) or []
        by_num = {str(c.index): c for c in latest}
        sent_keys = _SCOPE_SENT_KEYS.setdefault(ctx.scope.scope_id, {})
        for token in raw_ids[:room]:
            key = str(token).strip()
            cand = bucket.get(key) or by_num.get(key)
            if cand is None or cand.filename in seen_files:
                continue
            path = media_dir / cand.filename
            if not path.is_file():
                continue
            seen_files.add(cand.filename)
            sent_keys[cand.sha256] = now
            if cand.source_url:
                sent_keys[cand.source_url] = now
            chosen.append(cand)

    if not chosen:
        msg = "未找到对应的候选图片（可能已过期或编号无效），请先调用 search_images 重新搜图。"
        return ToolResult(ok=False, error="images_not_found", display_text=msg, llm_summary=msg)

    outbound = tuple(
        OutboundItem(
            kind="image",
            media_url=f"/wechat/agent/media/{c.filename}",
            media_file=c.filename,
        )
        for c in chosen
    )
    total_queued = already_queued + len(chosen)
    return ToolResult(
        ok=True,
        data={"sent": [{"num": c.index, "id": c.image_id, "file": c.filename} for c in chosen],
              "count": len(chosen), "total_queued": total_queued},
        display_text=f"已选好 {len(chosen)} 张原图准备发送。",
        llm_summary=(
            f"已追加 {len(chosen)} 张原图（本轮累计 {total_queued}/{_MAX_SEND_PER_TURN} 张），将在本轮回复中发出。"
            "若已满足要求请直接自然回复；若用户要更多张且还有额度，可换不同关键词再调一次 search_images 补齐。"
        ),
        outbound_media=outbound,
    )


def register_image_tools(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="search_images",
            commands=("/搜图",),
            expose_to_llm=True,
            expensive=True,
            help_group="实用",
            help_usage="/搜图 <关键词>",
            help_desc="联网搜图并生成编号预览供挑图发送",
            description=(
                "联网搜索图片并返回带 1~N 编号的预览拼图，供你肉眼筛选后调用 send_images 发送原图。"
                "用户要找照片/配图/角色图/风景图/人物照，或者对刚发出的图片表示不满意/嫌弃（如'穿太多了'、'太糊了'、'不对'、'换一批'、'再来几张'）时，"
                "都应主动换简洁关键词调用本工具重找，不要只嘴上调侃不干活。"
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "简短干净的搜索引擎关键词（2~5 个词，如 '桜空もも 水着 写真' 或 '富士山 樱花'）；绝不要写'请附预览'、'非裸露'等指令句",
                    },
                    "count": {"type": "integer", "minimum": 1, "maximum": 12, "description": "候选图数量，默认 6，用户要多张时可传 10~12"},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            handler=_h_search_images,
        )
    )
    registry.register(
        ToolSpec(
            name="send_images",
            expose_to_llm=True,
            description=(
                "发送刚刚通过 search_images 搜到的候选原图。看清拼图编号后传入 ids（如 [\"1\", \"3\"]）。"
                "用户没指定数量时挑 1~4 张最清晰的直接发；用户明确要多张（如 10 张、20 张）时可把合适的都选上，"
                "并支持换不同关键词再搜 1~2 轮累加补齐（单轮总计最多 18 张，自动过滤已发重复图）。"
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "maxItems": 12,
                        "description": "要发送的候选图编号（如 \"1\", \"3\"）或 image id 列表",
                    },
                },
                "required": ["ids"],
                "additionalProperties": False,
            },
            handler=_h_send_images,
        )
    )
