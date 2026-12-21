"""Download, budget and review public media before issuing any references."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from . import (
    assets,
    features,
    interrupts,
    media,
    quota,
    share_media,
    share_review,
    video,
    vision,
)
from .contracts import Rejected, digest
from .public_http import remaining
from .runtime import check_lease, read_deadline
from .storage import capabilities


def denial(db, run, clip=False):
    if not features.allowed(db, run["s"], "share_media") or not features.allowed(db, run["s"], "shares"):
        return "feature_disabled"
    limits = video.settings(db, run["s"])
    if not limits.enabled or not (limits.download_mb if clip else limits.max_images):
        return "feature_disabled"
    if "links.media" not in capabilities(db, run["s"], run["actor"]):
        return "permission_denied"
    return ""


class Collector:
    def __init__(self, turn, run, access, workspace, egress):
        self.workspace, self.egress = workspace, egress
        self.turn, self.run = turn, run
        self.key = workspace.key
        self.denial, self.limit, self.search_limit = access.denial, access.limit, access.search_limit
        self.asked, self.send, self.access = access.may_read, access.can_deliver, access

    def _read(self, url, end):
        try:
            with self.turn.store.read() as db:
                check_lease(db, self.run, self.turn.clock())
            data = BytesIO()
            self.turn.web.download(
                self.egress.open(url),
                data,
                kind="image",
                max_bytes=assets.MAX_IMAGE,
                timeout_s=remaining(end),
            )
            return self._validated(data.getvalue())
        except (TimeoutError, OSError, ValueError, ImportError):
            return "media_unavailable"

    @staticmethod
    def _validated(raw):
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

    def _reserve(self, candidates, *, search):
        with self.turn.store.write() as db:
            check_lease(db, self.run, self.turn.clock())
            if code := denial(db, self.run):
                raise Rejected(code)
            used, count = db.execute(
                "SELECT coalesce(sum(reserved),0),count(*) FROM media_reads WHERE s=? AND run=?", self.key[:2]
            ).fetchone()
            jobs = []
            for ref, index, url in candidates:
                if (
                    count >= (self.search_limit if search else self.limit)
                    or used + assets.MAX_IMAGE > media.MAX_BATCH
                ):
                    break
                if db.execute(
                    "INSERT OR IGNORE INTO media_reads VALUES(?,?,?,?)",
                    (*self.key[:2], digest(url), assets.MAX_IMAGE),
                ).rowcount:
                    jobs.append((ref, index, url))
                    count += 1
                    used += assets.MAX_IMAGE
            return jobs

    def _clip_asset(self, ref, page, timeout):
        """One explicitly requested public video. Keep download, transcode and frame review inside the run."""
        if self.access.clip_denial:
            return self.access.clip_denial
        if not self.access.clip or not self.access.can_deliver or ref not in self.workspace.sources or not page or not page.video:
            return "media_unavailable"
        with self.turn.store.write() as db:
            now = self.turn.clock()
            live = check_lease(db, self.run, now)
            if code := denial(db, self.run, True):
                return code
            cfg = video.settings(db, self.run["s"])
            timeout = min(timeout, (read_deadline(self.run) - now) / 1000 - 3)
            if timeout < 1 or not quota.can_review(db, live, now, self.turn.budget, select=True, visual=True):
                return "budget_exhausted"
            if db.execute("SELECT 1 FROM media_reads WHERE s=? AND run=?", self.key[:2]).fetchone():
                return "repeated_request"
            db.execute(
                "INSERT INTO media_reads VALUES(?,?,?,?)",
                (*self.key[:2], digest(page.video), cfg.source_limit(False)),
            )
        try:
            self.egress.open(page.video)
            with TemporaryDirectory(dir=self.turn.store.root) as folder:
                visual = share_media.prepare_clip(
                    self.turn, self.run, page, Path(folder), cfg, time.monotonic() + timeout, False
                )
                interrupts.check(self.turn, self.run)
                if self.turn.clock() + 6000 >= read_deadline(self.run):
                    return "budget_exhausted"
                denied = share_review.review(
                    self.turn,
                    self.run,
                    [{"ref": ref, "ordinal": 1}],
                    images=[vision.image_part(visual.preview)],
                    visual_sources=("video_frame",),
                )
                if denied:
                    return "review_inconclusive" if denied == share_review.UNKNOWN else "policy_denied"
                handle = self.workspace.publish(ref, 1, (visual.path, "video/mp4", visual.preview))
                return {
                    "ref": ref,
                    "ordinal": 1,
                    "asset_id": handle,
                    "kind": "video",
                    "mime": "video/mp4",
                    "coverage": "sampled_frames",
                }
        except Rejected as exc:
            if str(exc) not in share_media.NOTES:
                raise
            if str(exc) == "video_duration":
                return "video_duration"
            if str(exc) in ("media_limit", "video_size"):
                return "media_too_large"
            return (
                "service_unavailable"
                if str(exc) in ("media_low_space", "video_tools")
                else "media_unavailable"
            )
        except TimeoutError:
            return "read_timeout"
        except (ValueError, OSError):
            return "media_unavailable"

    def gather_clip(self, ref, page, reply, timeout):
        result = self._clip_asset(ref, page, timeout)
        if isinstance(result, str):
            reply["gaps"] = [{"ref": ref, "safe_code": result, "kind": "video"}]
        else:
            reply.update(assets=[result], asset_ids=[result["asset_id"]])

    def gather(self, candidates, reply, timeout, *, search=False):
        if not self.asked or self.denial or not candidates:
            reply["gaps"] = [
                {"safe_code": self.denial or ("empty_result" if self.asked else "missing_authorization")}
            ]
            return
        timeout = min(timeout, (read_deadline(self.run) - self.turn.clock()) / 1000 - 2)
        if timeout <= 0:
            reply["gaps"] = [{"safe_code": "budget_exhausted"}]
            return
        jobs = self._reserve(candidates, search=search)
        if not jobs:
            reply["gaps"] = [{"safe_code": "budget_exhausted"}]
            return
        end = time.monotonic() + min(timeout, 12)
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="public-image") as pool:
            downloads = list(pool.map(lambda job: self._read(job[2], end), jobs))
        self._publish(candidates, jobs, downloads, reply)

    def reserve_screen(self, ref, ordinal, url, scroll):
        if not self.asked or self.denial or self.access.clip:
            raise Rejected(self.denial or "permission_denied")
        jobs = self._reserve([(ref, ordinal, digest("screen", url, scroll))], search=False)
        if not jobs:
            raise Rejected("budget_exhausted")
        return jobs

    def capture(self, jobs, png, reply):
        self._publish(jobs, jobs, [self._validated(png)], reply)

    def _publish(self, candidates, jobs, downloads, reply):
        images, gaps = [], []
        reserved = {url for _, _, url in jobs}
        gaps.extend(
            {"ref": ref, "ordinal": ordinal, "safe_code": "budget_exhausted"}
            for ref, ordinal, url in candidates
            if url not in reserved
        )
        for (ref, ordinal, _), result in zip(jobs, downloads):
            interrupts.check(self.turn, self.run)
            if isinstance(result, str):
                gaps.append({"ref": ref, "ordinal": ordinal, "safe_code": result})
                continue
            with self.turn.store.read() as db:
                now = self.turn.clock()
                live = check_lease(db, self.run, now)
                enough = quota.can_review(db, live, now, self.turn.budget, select=self.send, visual=True)
            if not enough or now + (6000 if self.send else 3000) >= read_deadline(self.run):
                gaps.append({"ref": ref, "ordinal": ordinal, "safe_code": "budget_exhausted"})
                continue
            denied = share_review.review(
                self.turn,
                self.run,
                [{"ref": ref, "ordinal": ordinal}],
                images=[vision.image_part(result[2])],
                visual_sources=("image",),
            )
            if denied:
                code = "review_inconclusive" if denied == share_review.UNKNOWN else "policy_denied"
                gaps.append({"ref": ref, "ordinal": ordinal, "safe_code": code})
                continue
            asset_id = self.workspace.publish(ref, ordinal, result)
            images.append({"ref": ref, "ordinal": ordinal, "asset_id": asset_id})
        reply.update(assets=images, asset_ids=[i["asset_id"] for i in images], gaps=gaps)
