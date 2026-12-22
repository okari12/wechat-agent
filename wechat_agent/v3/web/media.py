"""One bounded download and publication path for all public images and video."""

from __future__ import annotations

import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from ..contracts import MAX_VIDEO_CANDIDATES, Rejected, digest
from ..execution.tools import schema
from ..intake import interrupts
from ..media import library as media
from ..media import video, vision
from ..persistence.runtime import check_lease, read_deadline
from ..persistence.storage import capabilities
from ..policy import features
from ..workspace import assets
from . import screening as share_review
from . import sources as share_sources
from .http import Unsafe, remaining

_ERRORS = {
    "media_limit", "media_too_large", "egress_denied", "login_required", "restricted", "video_size",
    "video_invalid", "video_duration", "video_tools", "media_unreadable", "media_timeout", "media_missing",
    "media_disabled", "media_low_space",
}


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
        raise Rejected(str(exc) if str(exc) in _ERRORS else "media_unreadable") from None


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
    if inspect:
        end = min(end, time.monotonic() + (cfg.analysis_timeout_s or 30))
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
    share_review.mark(turn, run, "video", "frames")
    if inspect:
        return None, sheet
    path, method = video.fit(source, folder, info, cfg, end)
    share_review.mark(turn, run, "video", method)
    return path, sheet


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


def offered_read(tool, access, *, images_only=False, enabled=True):
    """Advertise only available options. Older requests still get text and a media gap.

    The underlying read validates the original typed options and checks the same live
    grant before any download. A local preview may still specify include_media=false.
    """
    if enabled and access.may_read and (not access.denial or not images_only and not access.clip_denial):
        return tool
    fn = tool.spec["function"]
    params = fn["parameters"]
    fields = {k: v for k, v in params["properties"].items() if k not in ("include_media", "purpose")}
    return replace(tool, spec=schema(tool.name, fn["description"], fields,
                                     optional=fields.keys() - set(params["required"])), specialize=tool.resolve)


def denial(db, run, clip=False):
    if not features.allowed(db, run["s"], "share_media") or not features.allowed(db, run["s"], "shares"):
        return "feature_disabled"
    limits = video.settings(db, run["s"])
    if not limits.enabled or not (limits.download_mb if clip else limits.max_images):
        return "feature_disabled"
    if share_sources.automatic(run) and not ((cfg := share_sources.settings(db, run["s"])) and cfg["auto"]):
        return "permission_denied"
    grants = capabilities(db, run["s"], run["actor"])
    if run["job"]:
        bound = dict(run).get("bound_task", {})
        grants &= set(bound.get("grants", ()))
        if ("video" if clip else "image") not in bound.get("outputs", ()):
            return "permission_denied"
    if not {"links.read", "links.media"} <= grants:
        return "permission_denied"
    return ""


class Collector:
    def __init__(self, turn, run, access, workspace, egress):
        self.workspace, self.egress = workspace, egress
        self.turn, self.run = turn, run
        self.key = workspace.key
        self.denial, self.limit, self.search_limit = access.denial, access.limit, access.search_limit
        self.asked, self.access = access.may_read, access

    def _read(self, page, url, end, limit):
        try:
            with self.turn.store.read() as db:
                check_lease(db, self.run, self.turn.clock())
            data = BytesIO()
            download(self.turn.web, page, url, data, "image", limit, end, self.egress)
            return original_image(data.getvalue())
        except Rejected as exc:
            if str(exc) not in _ERRORS:
                raise
            return self._failure(str(exc))
        except (TimeoutError, OSError, ValueError, ImportError):
            return "media_unreadable"

    @staticmethod
    def _failure(code):
        if code in ("video_duration", "egress_denied", "media_too_large", "login_required", "media_unreadable"):
            return code
        if code in ("media_limit", "video_size"):
            return "media_too_large"
        if code in ("media_low_space", "video_tools"):
            return "service_unavailable"
        return "access_wall" if code == "restricted" else "media_unreadable"

    def _reserve(self, candidates, *, search, size=assets.MAX_IMAGE):
        with self.turn.store.write() as db:
            check_lease(db, self.run, self.turn.clock())
            if code := denial(db, self.run):
                raise Rejected(code)
            used, count = db.execute(
                "SELECT coalesce(sum(reserved),0),count(*) FROM media_reads WHERE s=? AND run=? AND target!='video'", self.key[:2]
            ).fetchone()
            jobs = []
            for ref, index, url in candidates:
                if (
                    count >= (self.search_limit if search else self.limit)
                    or used + size > media.MAX_BATCH
                ):
                    break
                if db.execute(
                    "INSERT OR IGNORE INTO media_reads VALUES(?,?,?,?)",
                    (*self.key[:2], digest(url), size),
                ).rowcount:
                    jobs.append((ref, index, url))
                    count += 1
                    used += size
            return jobs

    def _clip_asset(self, ref, page, timeout, inspect):
        """Inspect-only reads publish sampled pixels, never the video."""
        if self.access.clip_denial:
            return self.access.clip_denial
        if page and page.video_gap:
            return page.video_gap
        if not inspect and not self.access.can_deliver or ref not in self.workspace.sources or not page or not page.video:
            return "media_unavailable"
        with self.turn.store.write() as db:
            now = self.turn.clock()
            check_lease(db, self.run, now)
            if code := denial(db, self.run, True):
                return code
            cfg = video.settings(db, self.run["s"])
            timeout = min(timeout, (read_deadline(self.run) - now) / 1000 - 3)
            if timeout < 1:
                return "budget_exhausted"
            if not db.execute("INSERT OR IGNORE INTO media_reads VALUES(?,?,'video',?)",
                              (*self.key[:2], cfg.source_limit(inspect))).rowcount:
                return "repeated_request"
        try:
            with TemporaryDirectory(dir=self.turn.store.root) as folder:
                path, preview = prepare_clip(
                    self.turn, self.run, page, Path(folder), cfg, time.monotonic() + timeout, inspect,
                    boundary=self.egress,
                )
                interrupts.check(self.turn, self.run)
                if inspect:
                    return {"preview": self.workspace.publish("inspection", 1, (preview, "image/png", preview))}
                handle = self.workspace.publish(ref, 1, (path, "video/mp4", preview))
                return {
                    "ref": ref,
                    "ordinal": 1,
                    "asset_id": handle,
                    "kind": "video",
                    "mime": "video/mp4",
                    "coverage": "sampled_frames",
                }
        except Rejected as exc:
            if str(exc) not in _ERRORS:
                raise
            return self._failure(str(exc))
        except TimeoutError:
            return "read_timeout"
        except (ValueError, OSError):
            return "media_unreadable"

    def gather_clip(self, ref, page, reply, timeout, *, inspect=False):
        result = self._clip_asset(ref, page, timeout, inspect)
        if isinstance(result, str):
            reply.setdefault("gaps", []).append({"ref": ref, "safe_code": result, "kind": "video"})
            if result == "media_unavailable" and (not page or not page.video):
                reply.setdefault("hint", "本页未找到可用视频流，可跟进详情页或核对其他公开来源。")
        elif inspect:
            reply.update(result, coverage="sampled_frames")
        else:
            reply.setdefault("assets", []).append(result)
            reply.setdefault("asset_ids", []).append(result["asset_id"])

    def gather(self, candidates, reply, timeout, *, search=False, pages):
        if not self.asked or self.denial or not candidates:
            reply["gaps"] = [
                {"safe_code": self.denial or ("empty_result" if self.asked else "missing_authorization")}
            ]
            return
        timeout = min(timeout, (read_deadline(self.run) - self.turn.clock()) / 1000 - 2)
        if timeout <= 0:
            reply["gaps"] = [{"safe_code": "budget_exhausted"}]
            return
        slots = min(len(candidates), self.search_limit if search else self.limit)
        size = min(assets.MAX_IMAGE, media.MAX_BATCH // max(1, slots))
        jobs = self._reserve(candidates, search=search, size=size)
        if not jobs:
            reply["gaps"] = [{"safe_code": "budget_exhausted"}]
            return
        end = time.monotonic() + min(timeout, 12)
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="public-image") as pool:
            downloads = list(pool.map(lambda job: self._read(pages[job[:2]], job[2], end, size), jobs))
        self._publish(candidates, jobs, downloads, reply)

    def reserve_screen(self, ref, ordinal, url, scroll):
        if not self.asked or self.denial or self.access.clip:
            raise Rejected(self.denial or "permission_denied")
        jobs = self._reserve([(ref, ordinal, digest("screen", url, scroll))], search=False)
        if not jobs:
            raise Rejected("budget_exhausted")
        return jobs

    def capture(self, jobs, png, reply):
        self._publish(jobs, jobs, [original_image(png)], reply)

    def _publish(self, candidates, jobs, downloads, reply):
        interrupts.check(self.turn, self.run)
        images = []
        reserved = {url for _, _, url in jobs}
        gaps = [{"ref": ref, "ordinal": ordinal, "safe_code": "budget_exhausted"}
                for ref, ordinal, url in candidates if url not in reserved]
        for (ref, ordinal, _), result in zip(jobs, downloads):
            if isinstance(result, str):
                gaps.append({"ref": ref, "ordinal": ordinal, "safe_code": result})
            else:
                asset_id = self.workspace.publish(ref, ordinal, result)
                images.append({"ref": ref, "ordinal": ordinal, "asset_id": asset_id})
        reply.update(assets=images, asset_ids=[i["asset_id"] for i in images], gaps=gaps)
