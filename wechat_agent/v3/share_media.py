"""Prepare public visuals in a private workspace. Publish only reviewed, verified parts."""
from __future__ import annotations

import shutil
import time
from dataclasses import dataclass, replace
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from . import assets, features, media, share_sources, video, vision
from .contracts import MAX_SHARE_IMAGES, MAX_VIDEO_CANDIDATES, Rejected
from .public_http import Unsafe, remaining
from .runtime import check_lease
from .share_review import mark

NOTES = {
    "media_limit": "附件超过本群下载上限。",
    "media_too_large": "附件超过本群下载上限。",
    "egress_denied": "附件地址未通过外发安全检查。",
    "login_required": "原站要求登录，无法获取附件。",
    "restricted": "原站限制访问，无法获取附件。",
    "video_size": "视频压缩后仍无法满足本群发送大小限制。",
    "video_invalid": "无法完整读取或转换该视频。",
    "video_duration": "视频时长超过本群上限。",
    "video_tools": "服务端缺少视频处理工具。",
    "media_unreadable": "暂时没能读取分享中的附件。",
    "media_timeout": "读取附件超时。",
    "media_missing": "没有找到可以读取的公开配图或视频。",
    "media_disabled": "本群未启用这类附件。",
    "media_low_space": "可用空间不足，已暂停附件下载。",
}


@dataclass(frozen=True)
class Visual:
    kind: str
    preview: bytes
    path: Path | None = None
    asset: str = ""
    original: bytes = b""


@dataclass(frozen=True)
class Attachment:
    kind: str
    text: str
    asset: str
    size: int
    sha: str
    mime: str


@dataclass(frozen=True)
class Result:
    text: str
    parts: tuple[Attachment, ...]


@dataclass(frozen=True)
class Material:
    visuals: tuple[Visual, ...] = ()
    note: str = ""
    reused: bool = False

    def sources(self):
        return tuple("video_frame" if v.kind == "video" else "image" for v in self.visuals)

    def images(self):
        return tuple(vision.image_part(v.preview) for v in self.visuals)

    def attachments(self, forward, root):
        if not forward:
            return ()
        parts = []
        for i, visual in enumerate(self.visuals, 1):
            if not visual.asset:
                continue
            if visual.kind == "video":
                size, checksum = assets.video_info(root, visual.asset, verify=False)
                mime = "video/mp4"
                fallback = "设备暂时无法发送这段视频。"
            else:
                raw = visual.original or visual.preview
                size, checksum = len(raw), sha256(raw).hexdigest()
                mime, _ = media.inspect_bytes(raw)
                fallback = f"第 {i} 张分享图片暂时无法发送。"
            parts.append(Attachment(visual.kind, fallback, visual.asset, size, checksum, mime))
        return tuple(parts)


def enabled(db, s):
    return bool(share_sources.settings(db, s) and video.settings(db, s).enabled)


def policy(db, turn, run, action):
    explicit = action in ("forward_share", "inspect_share")
    if not explicit and not share_sources.automatic(run):
        return "", None
    s = run["s"]
    cfg = video.settings(db, s)
    if (not cfg.enabled or not features.allowed(db, s, "share_media")
            or not getattr(turn.web, "allow_media", False) or not getattr(turn.provider, "supports_vision", False)):
        if explicit:
            raise Rejected("skill_disabled")
        return "", None
    return ("inspect" if action == "inspect_share" else "forward"), cfg


def lookup(turn, run, key, mode):
    with turn.store.read() as db:
        check_lease(db, run, turn.clock())
        hit = share_sources.cached(db, run, key, turn.clock())
        if not hit:
            return None, None
        parts = db.execute("SELECT * FROM share_payloads WHERE s=? AND cache_key=? ORDER BY part",
                           (run["s"], key)).fetchall()
    if not mode and not parts:
        return hit, Material(reused=True)
    if (not mode or not 1 <= len(parts) <= MAX_SHARE_IMAGES + 1 or
            sum(row["kind"] == "video" for row in parts) > 1 or
            sum(row["kind"] == "image" for row in parts) > MAX_SHARE_IMAGES):
        return None, None
    found = []
    try:
        for row in parts:
            preview = assets.load_image(turn.store.root, row["preview"])
            if row["kind"] == "video" and mode == "forward":
                assets.video_info(turn.store.root, row["asset"])
            raw = b""
            if row["kind"] == "image" and row["asset"] != row["preview"]:
                raw = assets.load_image(turn.store.root, row["asset"])
                checked = original_image(raw)
                if isinstance(checked, str) or checked[2] != preview:
                    return None, None
            found.append(Visual(row["kind"], preview, asset=row["asset"], original=raw))
    except (OSError, ValueError):
        return None, None
    mark(turn, run, "share", "media_cache_hit")
    return dict(hit, coverage=parts[0]["coverage"]), Material(tuple(found), reused=True)


def download(reader, page, url, file, kind, limit, end, boundary=None):
    try:
        route = page.media_request(url)
        options = {"route": route} if route else {}
        if boundary:
            url = boundary.open(url, **options)
        reader.download(url, file, kind=kind, max_bytes=limit, timeout_s=remaining(end), **options)
    except Unsafe as exc:
        if str(exc) in ("nonpublic", "invalid_url", "outside_requested_site", "egress_denied"):
            raise Rejected("egress_denied") from None
        raise Rejected(str(exc) if str(exc) in NOTES else "media_unreadable") from None


def _source(turn, run, page, source, cap, end, boundary):
    """One lease, deadline and byte allowance across all variants of this exact video."""
    links = tuple(dict.fromkeys((page.video, *page.video_candidates)))[:MAX_VIDEO_CANDIDATES]
    for i, link in enumerate(links):
        with turn.store.read() as db:
            check_lease(db, run, turn.clock())
        try:
            with source.open("xb") as stream:
                download(turn.web, page, link, stream, "video", cap, end, boundary)
            if source.stat().st_size > cap:
                raise Rejected("media_limit")
            return video.probe(source, end)
        except (Rejected, OSError) as exc:
            if i + 1 == len(links) or isinstance(exc, Rejected) and str(exc) not in ("media_unreadable", "video_invalid"):
                raise
            cap -= source.stat().st_size
            if cap <= 0:
                raise Rejected("media_limit") from None
            source.unlink()


def prepare_clip(turn, run, page, folder, cfg, end, inspect, *, boundary=None):
    cap = cfg.source_limit(inspect)
    if not cap:
        raise Rejected("media_disabled")
    duration = getattr(turn.web, "duration", None)
    seconds = cfg.seconds(inspect, duration(page.url) if duration else None)
    if page.duration:
        video.check_duration(page, seconds)
    if page.video_bytes > cap:
        raise Rejected("media_limit")
    if shutil.disk_usage(folder).free < cap + (cfg.send_mb+512)*video.MiB:
        raise Rejected("media_low_space")
    source = folder/"source.mp4"
    info = _source(turn, run, page, source, cap, end, boundary)
    video.check_duration(info, seconds)
    sheet = video.frames(source, info, end)
    media.inspect_bytes(sheet)
    mark(turn, run, "video", "frames")
    if inspect:
        return Visual("video", sheet)
    path, method = video.fit(source, folder, info, cfg, end)
    mark(turn, run, "video", method)
    return Visual("video", sheet, path=path)


def original_image(raw):
    """Originals and previews must represent the same single frame without location metadata."""
    try:
        from PIL import Image

        if len(raw) > assets.MAX_IMAGE:
            return "media_too_large"
        mime, _ = media.inspect_bytes(raw)
        if mime not in ("image/png", "image/jpeg", "image/webp"):
            return "media_unavailable"
        with Image.open(BytesIO(raw)) as image:
            if getattr(image, "n_frames", 1) != 1 or image.getexif().get(34853) or "xmp" in image.info:
                return "policy_denied"
        preview = vision.normalized_png(raw, limit=1080)
        if len(preview) > assets.MAX_IMAGE:
            return "media_too_large"
        return raw, mime, preview
    except (TimeoutError, OSError, ValueError, ImportError):
        return "media_unavailable"

def _pictures(turn, run, page, cfg, end, *, keep=False):
    if not cfg.max_images:
        raise Rejected("media_disabled")
    result, left = [], media.MAX_BATCH
    for url in page.images[:cfg.max_images]:
        with turn.store.read() as db:
            check_lease(db, run, turn.clock())
        data = BytesIO()
        if not left:
            raise Rejected("media_limit")
        download(turn.web, page, url, data, "image", min(assets.MAX_IMAGE if keep else media.MAX_BYTES, left), end)
        raw = data.getvalue()
        left -= len(raw)
        if left < 0:
            raise Rejected("media_limit")
        if keep:
            checked = original_image(raw)
            if isinstance(checked, str):
                raise Rejected(checked)
            result.append(Visual("image", checked[2], original=raw))
        else:
            media.inspect_bytes(raw)
            result.append(Visual("image", vision.normalized_png(raw, limit=1080)))
    return tuple(result)


def gather(turn, run, page, folder, cfg, mode):
    if not mode:
        return Material()
    inspect = mode == "inspect"
    cap = (cfg.analysis_timeout_s or 30) if inspect else 65
    end = time.monotonic()+min(cap, (run["until_ms"]-turn.clock())/1000-24)
    keep = not inspect and run["s"] in turn.bundle_rooms
    if keep and page.video and page.images and cfg.max_images:
        clip = _gather(turn, run, replace(page, images=()), folder, cfg, end, inspect, keep)
        album = _gather(turn, run, replace(page, video=""), folder, cfg, end, inspect, keep)
        return Material(album.visuals + clip.visuals, clip.note or album.note)
    return _gather(turn, run, page, folder, cfg, end, inspect, keep)


def _gather(turn, run, page, folder, cfg, end, inspect, keep):
    try:
        if page.video:
            return Material((prepare_clip(turn, run, page, folder, cfg, end, inspect),))
        if page.images:
            return Material(_pictures(turn, run, page, cfg, end, keep=keep))
        if share_sources.automatic(run):
            return Material()
        raise Rejected("media_missing")
    except (Rejected, Unsafe) as exc:
        if str(exc) in ("lease_lost", "access_changed"):
            raise
        code = str(exc) if str(exc) in NOTES else "media_unreadable"
    except TimeoutError:
        code = "media_timeout"
    except (ImportError, ValueError, OSError):
        code = "media_unreadable"
    mark(turn, run, "share_media", code)
    return Material(note=NOTES[code])


def save(turn, run, key, source, page, material):
    """The TTL and scope of an artifact are those of its text. Never persist signed CDN links."""
    if material.reused or not key or material.note and not material.visuals:
        return material
    s, root = run["s"], turn.store.root
    created, rows, stored = [], [], []
    try:
        for i, item in enumerate(material.visuals):
            preview = assets.render_share(root, item.preview)
            created.append(preview)
            if item.original:
                name = assets.original(root, item.original, media.inspect_bytes(item.original)[0])
                created.append(name)
            elif item.kind == "image":
                name = preview
            elif item.path:
                name = assets.publish_video(root, item.path)
                created.append(name)
            else:
                name = ""
            rows.append((s, key, i, item.kind, name, preview, page.status))
            stored.append(replace(item, asset=name, path=None))
        if material.note:
            return Material(tuple(stored), material.note)
        with turn.store.write() as db:
            now = turn.clock()
            check_lease(db, run, now)
            share_sources.save(db, s, key, source, page, now)
            db.executemany("INSERT INTO share_payloads VALUES(?,?,?,?,?,?,?)", rows)
    except BaseException:
        for name in created:
            (root/name).unlink(missing_ok=True)
        raise
    return Material(tuple(stored))
