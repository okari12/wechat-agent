"""One revision's opaque handles. The task checkpoint owns the selection, never a second transaction."""
from . import artifacts, assets, derived, vision
from .contracts import MAX_SHARE_IMAGES, Rejected, digest
from .execution.tools import State
from .runtime import check_lease
from .storage import trace


class Workspace:
    def __init__(self, turn, run, access):
        self.turn, self.run, self.access = turn, run, access
        self.key = run["s"], run["id"], run["revision"]
        self.owner = digest("workspace-v2", self.key, run["actor"], run["policy"], run["access"], run["memory"])
        self._data, self.sources, self.shown = {}, {}, set()
        self.files = self.chosen = None
        self.products = derived.Products(access.audience)

    def register(self, kind, value, *, version=""):
        handle = digest(self.owner, kind, version, value)[:32]
        self._data[handle] = (kind, value)
        return handle

    def tracking(self):
        def refresh(observations):
            fields = {"text", "title", "source", "coverage", "speaker", "at"}
            for index, step in enumerate(observations, 1):
                reply = step["result"]
                if reply.get("source") != "memory" and (items := reply.get("items")):
                    rows = [{k: row[k] for k in fields & row.keys()} for row in items]
                    reply["evidence_id"] = self.register("evidence", rows, version=index)
                if "value" in reply:
                    self.register("data", reply["value"])
        def restore(state):
            self.shown.update(state.get("shown", ()))
            self.chosen = artifacts.restored(self.turn, self.run, state["chosen"])
        return State("workspace", lambda: {"chosen": self.chosen, "shown": sorted(self.shown)}, restore, refresh)

    def data_ids(self):
        return tuple(self._data)

    def read(self, handle):
        with self.turn.store.read() as db:
            check_lease(db, self.run, self.turn.clock())
            if not isinstance(handle, str) or handle not in self._data:
                raise Rejected("invalid_asset")
            return self._data[handle]

    def publish(self, ref, position, downloaded, *, derivation=None):
        if derivation:
            self.invalidate()
        return artifacts.publish(self.turn, self.run, ref, position, downloaded, derivation=derivation)

    def reissue(self, db, now, asset):
        check_lease(db, self.run, now)
        row = artifacts.lookup(db, self.run, now, asset=asset)
        if row["source"] in ("derived", "automatic") or row["mime"] == "video/mp4":
            raise Rejected("media_unavailable")
        self.access.authorize(db)
        trace(db, *self.key[:2], "share_media", "media_cache_hit", now)
        return row["handle"] or artifacts.issue(db, self.run, asset)

    def handles(self):
        with self.turn.store.read() as db:
            now = self.turn.clock()
            check_lease(db, self.run, now)
            rows = db.execute(
                "SELECT h.handle,a.source FROM read_handles h JOIN artifacts a ON a.s=h.s AND a.id=h.asset "
                "WHERE h.s=? AND h.run=? AND h.revision=? AND a.expires>? ORDER BY h.rowid", (*self.key, now))
            return [h for h, src in rows if src != "inspection" and (src != "derived" or h in self.products.latest)]

    def checked(self, db, now, handle):
        check_lease(db, self.run, now)
        row = artifacts.lookup(db, self.run, now, handle=handle)
        if row["source"] != "derived":
            self.access.authorize(db, row["mime"] == "video/mp4")
        elif row["run"] != self.run["id"] or handle not in self.products.latest:
            raise Rejected("invalid_asset")
        else:
            self.products.verify(db, row, handle)
        return row

    def pixels(self, handle):
        with self.turn.store.read() as db:
            row = self.checked(db, self.turn.clock(), handle)
        try:
            data = assets.load_image(self.turn.store.root, row["preview"])
        except (OSError, ValueError):
            raise Rejected("media_unavailable") from None
        if row["source"] == "derived":
            with self.turn.store.write() as db:
                derived.record_preview(db, self.checked(db, self.turn.clock(), handle), data)
        return data

    def preview(self, handle):
        return vision.image_part(self.pixels(handle))

    def choices(self, observations):
        latest = self.products.latest
        count = self.access.limit if self.access.can_deliver and not self.access.denial else 0
        seen = {o["result"].get("preview") or o["result"].get("checked_file") for o in observations}
        video = self.access.can_deliver and not self.access.clip_denial
        handles = [h for h in self.handles() if (h in seen if h in latest else count or video)]
        clip = video and any(a.get("kind") == "video" for o in observations for a in o["result"].get("assets", ()))
        return handles, len(latest) + count + int(clip) if handles else self.products.capacity + max(count, int(video))

    def invalidate(self):
        self.chosen = None

    def selection(self, db, now):
        rows = [self.checked(db, now, h) for h in self.chosen or ()]
        originals = [r for r in rows if r["source"] != "derived"]
        if any(r["handle"] not in self.shown for r in originals):
            raise Rejected("invalid_asset")
        if not self.access.matches(originals) or sum(r["mime"].startswith("image/") for r in rows) > MAX_SHARE_IMAGES:
            raise Rejected("invalid_asset")
        return rows

    @staticmethod
    def collect(store, before_ms):
        with store.write() as db:
            db.execute("DELETE FROM read_handles WHERE EXISTS (SELECT 1 FROM artifacts a "
                       "WHERE a.s=read_handles.s AND a.id=read_handles.asset AND a.expires<=?)", (before_ms,))
        return assets.sweep(store, before_ms=before_ms)
