"""One bounded download and publication path for all public images and video."""

from __future__ import annotations

import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import partial
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from ..contracts import MAX_VIDEO_CANDIDATES, Rejected, digest
from ..execution.tools import schema
from ..intake import interrupts
from ..media import library as media
from ..media import video
from ..persistence.runtime import check_lease, read_deadline, renew_step
from ..persistence.storage import capabilities
from ..policy import features
from ..workspace import assets
from . import clips as web_clips
from . import screening as share_review
from . import sources as share_sources
from .http import Unsafe, remaining
from .pictures import original_image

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


def _source(collector, page, source, cap, end, inspect, *, seconds=0):
    """One lease, deadline and byte allowance across all variants of this exact video."""
    turn, run = collector.turn, collector.run
    variants = tuple(dict.fromkeys(v for v in (page.video, *page.video_candidates) if v))[:MAX_VIDEO_CANDIDATES]
    if not variants:
        key = "video:ytdlp:" + digest(page.url, inspect)
        if key in collector.tried:
            raise Rejected("already_tried")
        collector.tried.add(key)
        with turn.store.read() as db:
            check_lease(db, run, turn.clock())
        try:
            url = collector.egress.open(page.url)
        except Unsafe:
            raise Rejected("egress_denied") from None
        web_clips.fetch_video(url, source, max_bytes=cap, max_duration=seconds, end=end)
        if source.stat().st_size > cap:
            raise Rejected("media_limit")
        return video.probe(source, end), key
    links = [(link, "video:" + digest(link, inspect)) for link in variants]
    links = [(link, key) for link, key in links if key not in collector.tried]
    if not links:
        raise Rejected("already_tried")
    for i, (link, key) in enumerate(links):
        collector.tried.add(key)
        with turn.store.read() as db:
            check_lease(db, run, turn.clock())
        try:
            with source.open("xb") as stream:
                download(turn.web, page, link, stream, "video", cap, end, collector.egress)
            if source.stat().st_size > cap:
                raise Rejected("media_limit")
            return video.probe(source, end), key
        except (Rejected, OSError) as exc:
            if i + 1 == len(links) or isinstance(exc, Rejected) and str(exc) not in ("media_unreadable", "video_invalid"):
                raise
            cap -= source.stat().st_size
            if cap <= 0:
                raise Rejected("media_limit") from None
            source.unlink()


def prepare_clip(collector, page, folder, cfg, end, inspect):
    turn, run = collector.turn, collector.run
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
    info, key = _source(collector, page, source, cap, end, inspect, seconds=seconds)
    with turn.store.write() as db:
        renew_step(db, run, turn.clock())
    video.check_duration(info, seconds)
    sheet = video.frames(source, info, end)
    media.inspect_bytes(sheet)
    share_review.mark(turn, run, "video", "frames")
    if inspect:
        return None, sheet, key
    with turn.store.write() as db:
        renew_step(db, run, turn.clock())
    path, method = video.fit(source, folder, info, cfg, end)
    with turn.store.write() as db:
        renew_step(db, run, turn.clock())
    share_review.mark(turn, run, "video", method)
    return path, sheet, key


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
        self.tried = set()
        self.denial, self.limit, self.search_limit = access.denial, access.limit, access.search_limit
        self.asked, self.access = access.may_read, access

    def _read(self, page, url, end, limit):
        try:
            with self.turn.store.read() as db:
                check_lease(db, self.run, self.turn.clock())
            data = BytesIO()
            download(self.turn.web, page, url, data, "image", limit, end, self.egress)
            raw = data.getvalue()
            result = original_image(raw)
            return result if isinstance(result, str) else (result, result[0] is not raw)
        except Rejected as exc:
            if str(exc) not in _ERRORS:
                raise
            if limit < assets.MAX_IMAGE and str(exc) in ("media_too_large", "media_limit"):
                return "media_bytes_limit"
            return self._failure(str(exc))
        except TimeoutError:
            return "read_timeout"
        except (OSError, ValueError, ImportError):
            return "media_unreadable"

    @staticmethod
    def _failure(code):
        if code == "media_timeout":
            return "read_timeout"
        if code in ("video_duration", "egress_denied", "media_too_large", "login_required", "media_unreadable"):
            return code
        if code in ("media_limit", "video_size"):
            return "media_too_large"
        if code in ("media_low_space", "video_tools"):
            return "service_unavailable"
        return "access_wall" if code == "restricted" else "media_unreadable"

    def _capacity(self, db, limit):
        # Failed transfers only occupy a digest in the checkpoint, never the byte ledger.
        count, size = db.execute(
            "SELECT count(*),coalesce(sum(reserved),0) FROM media_reads "
            "WHERE s=? AND run=? AND target!='video' AND target NOT LIKE 'video:%'", self.key[:2]
        ).fetchone()
        return limit - count, media.MAX_BATCH - size

    def _settle(self, key, limit, db, size):
        """Executed in the same transaction as asset + handle publication."""
        clip = key.startswith("video:")
        if code := denial(db, self.run, clip):
            raise Rejected(code)
        if clip:
            if len(self._video_keys(db)) >= MAX_VIDEO_CANDIDATES:
                raise Rejected("media_count_limit")
        else:
            count, left = self._capacity(db, limit)
            if count <= 0:
                raise Rejected("media_count_limit")
            if size > left:
                raise Rejected("media_bytes_limit")
        if not db.execute("INSERT OR IGNORE INTO media_reads VALUES(?,?,?,?)",
                          (*self.key[:2], key, size)).rowcount:
            raise Rejected("already_tried")

    def _available(self, limit):
        with self.turn.store.read() as db:
            check_lease(db, self.run, self.turn.clock())
            if code := denial(db, self.run):
                raise Rejected(code)
            return self._capacity(db, limit)

    def can_refill(self):
        return self.asked and not self.denial and min(self._available(self.search_limit)) > 0

    def _video_keys(self, db):
        return {row[0] for row in db.execute(
            "SELECT target FROM media_reads WHERE s=? AND run=? AND target LIKE 'video:%'", self.key[:2])}

    def _clip_asset(self, ref, page, timeout, inspect, *, ordinal=1):
        """Inspect-only reads publish sampled pixels, never the video."""
        if self.access.clip_denial:
            return self.access.clip_denial
        if page and page.video_gap:
            return page.video_gap
        online = bool(page and not page.video and page.url and self.access.clip and web_clips.online_enabled())
        if not inspect and not self.access.can_deliver or ref not in self.workspace.sources or not page or not (page.video or online):
            return "media_unavailable"
        with self.turn.store.read() as db:
            now = self.turn.clock()
            check_lease(db, self.run, now)
            if code := denial(db, self.run, True):
                return code
            cfg = video.settings(db, self.run["s"])
            clip_budget = max(timeout, cfg.analysis_timeout_s or 30, 60)
            timeout = min(clip_budget, (read_deadline(self.run) - now) / 1000 - 3)
            if timeout < 1:
                return "budget_exhausted"
            known = self._video_keys(db)
            if len(known) >= MAX_VIDEO_CANDIDATES:
                return "media_count_limit"
        self.tried.update(known)
        try:
            with TemporaryDirectory(dir=self.turn.store.root) as folder:
                path, preview, key = prepare_clip(self, page, Path(folder), cfg, time.monotonic() + timeout, inspect)
                settle = partial(self._settle, key, 0)
                interrupts.check(self.turn, self.run)
                if inspect:
                    return {"preview": self.workspace.publish("inspection", ordinal, (preview, "image/png", preview), settle=settle)}
                handle = self.workspace.publish(ref, ordinal, (path, "video/mp4", preview), settle=settle)
                return {
                    "ref": ref,
                    "ordinal": ordinal,
                    "asset_id": handle,
                    "kind": "video",
                    "mime": "video/mp4",
                    "coverage": "sampled_frames",
                }
        except Rejected as exc:
            if str(exc) in ("already_tried", "media_count_limit", "media_unavailable"):
                return str(exc)
            if str(exc) not in _ERRORS:
                raise
            return self._failure(str(exc))
        except TimeoutError:
            return "read_timeout"
        except (ValueError, OSError):
            return "media_unreadable"

    def gather_clip(self, ref, page, reply, timeout, *, inspect=False, ordinal=1):
        result = self._clip_asset(ref, page, timeout, inspect, ordinal=ordinal)
        if isinstance(result, str):
            reply.setdefault("gaps", []).append({"ref": ref, "ordinal": ordinal, "safe_code": result, "kind": "video"})
            if result == "media_unavailable" and (not page or not page.video):
                reply.setdefault("hint", "本页未找到可用视频流，可跟进详情页或核对其他公开来源。")
            return False
        elif inspect:
            reply.update(result, coverage="sampled_frames")
        else:
            reply.setdefault("assets", []).append(result)
            reply.setdefault("asset_ids", []).append(result["asset_id"])
        return True

    def gather_clips(self, ref, page, reply, timeout):
        done = set()
        end = time.monotonic() + max(timeout, 0)
        for ordinal, urls in page.videos[: min(self.limit, MAX_VIDEO_CANDIDATES)]:
            left = end - time.monotonic()
            if left < 2:
                break
            sub = replace(page, video=urls[0], video_candidates=urls, videos=(), duration=0, video_bytes=0)
            if self.gather_clip(ref, sub, reply, left, inspect=False, ordinal=ordinal):
                done.add(ordinal)
        return done

    def gather(self, candidates, reply, timeout, *, search=False, pages):
        if not self.asked or self.denial or not candidates:
            reply["gaps"] = [
                {"safe_code": self.denial or ("empty_result" if self.asked else "missing_authorization")}
            ]
            return
        timeout = min(timeout, (read_deadline(self.run) - self.turn.clock()) / 1000 - 2)
        if timeout <= 0:
            reply["gaps"] = [{"safe_code": "read_timeout"}]
            return
        limit = self.search_limit if search else self.limit
        end = time.monotonic() + min(timeout, 12)
        queue, seen, gaps = [], set(), []
        for ref, ordinal, url in candidates:
            key = digest(url)
            if key in self.tried or key in seen:
                gaps.append({"ref": ref, "ordinal": ordinal, "safe_code": "already_tried"})
            else:
                seen.add(key)
                queue.append((ref, ordinal, url, key))
        reply.setdefault("assets", [])
        reply.setdefault("asset_ids", [])
        reply.setdefault("gaps", []).extend(gaps)
        # Refill rejected slots in order. Never start more downloads than the remaining slots.
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="public-image") as pool:
            while queue:
                count, left = self._available(limit)
                if count <= 0 or left <= 0 or time.monotonic() >= end:
                    code = "media_count_limit" if count <= 0 else "media_bytes_limit" if left <= 0 else "read_timeout"
                    gaps.extend({"ref": r, "ordinal": i, "safe_code": code} for r, i, _, _ in queue)
                    break
                batch, queue = queue[:min(3, count)], queue[min(3, count):]
                self.tried.update(item[3] for item in batch)
                futures = [pool.submit(self._read, pages[r, i], url, end, min(left, assets.MAX_IMAGE))
                           for r, i, url, _ in batch]
                for (ref, ordinal, _, key), work in zip(batch, futures):
                    self._publish(ref, ordinal, key, limit, work.result(), reply)
        if reply["assets"] and gaps:
            reply["hint"] = "可换来源补图，仍不足就先发已核实的部分，并如实说明缺口。"

    def reserve_screen(self, ref, ordinal, url, scroll):
        if not self.asked or self.denial or self.access.clip:
            raise Rejected(self.denial or "permission_denied")
        key = digest("screen", url, scroll)
        if key in self.tried:
            raise Rejected("already_tried")
        count, left = self._available(self.limit)
        if count <= 0 or left <= 0:
            raise Rejected("media_count_limit" if count <= 0 else "media_bytes_limit")
        return ref, ordinal, key

    def capture(self, job, png, reply):
        result = original_image(png)
        if not isinstance(result, str):
            self.tried.add(job[2])
            result = result, result[0] is not png
        self._publish(*job, self.limit, result, reply)

    def _publish(self, ref, ordinal, key, limit, result, reply):
        interrupts.check(self.turn, self.run)
        item = {"ref": ref, "ordinal": ordinal}
        if not isinstance(result, str):
            data, converted = result
            try:
                source = "static:" + ref if converted else ref
                aid = self.workspace.publish(source, ordinal, data, settle=partial(self._settle, key, limit))
            except Rejected as exc:
                if str(exc) not in ("media_count_limit", "media_bytes_limit", "already_tried"):
                    raise
                result = str(exc)
            else:
                if converted:
                    item.update(converted=True, coverage="static_frame", mime=data[1])
                reply.setdefault("assets", []).append(dict(item, asset_id=aid))
                reply.setdefault("asset_ids", []).append(aid)
                return
        reply.setdefault("gaps", []).append(dict(item, safe_code=result))
