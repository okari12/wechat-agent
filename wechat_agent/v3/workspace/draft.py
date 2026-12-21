"""Shared lifetime of a local visual draft. The only transferable value is its handle."""

from __future__ import annotations

from ..contracts import Rejected, digest
from ..execution.tools import State
from ..intake import interrupts
from ..media import vision
from ..persistence.runtime import check_lease


class Draft:
    def __init__(self, turn, run, actions, kind, action, key):
        self.turn, self.run, self.actions = turn, run, actions
        self.kind, self.action = kind, action
        self.handles = []
        self.latest = self.source = ""
        self.identity = getattr(turn.illustrator, "identity", None)
        self.key = digest(kind, self.identity, key)

    def mount(self, workspace):
        self.workspace = workspace
        workspace.products.register(self.kind, self)

    def require(self, db):
        self.actions.require(db, self.run, self.action)
        if not self.identity or self.identity != getattr(self.turn.illustrator, "identity", None):
            raise Rejected("service_unavailable")

    def tracking(self):
        def dump():
            return {"key": self.key, "images": self.handles, "latest": self.latest, "source": self.source}

        def restore(state):
            if self.key != state["key"]:
                raise Rejected("service_unavailable")
            self.handles.extend(state["images"])
            self.latest, self.source = state["latest"], state["source"]

        return State(self.kind, dump, restore)

    def invalidate(self):
        self.workspace.invalidate()
        self.latest = self.source = ""

    def begin(self):
        # Even a failed correction supersedes any previous choice.
        self.invalidate()
        with self.turn.store.read() as db:
            check_lease(db, self.run, self.turn.clock())
            self.require(db)

    def publish(self, data, signature, *, source=""):
        preview = vision.normalized_png(data, limit=1080)
        interrupts.check(self.turn, self.run)
        handle = self.workspace.publish(
            "derived",
            len(self.handles) + 1,
            (data, "image/png", preview),
            derivation=(self.kind, digest(self.key, signature)),
        )
        self.handles.append(handle)
        self.latest, self.source = handle, source
        return {
            "safe_code": "ok",
            "asset_ids": [handle],
            "assets": [{"kind": "image", "asset_id": handle}],
            "preview_required": True,
        }
