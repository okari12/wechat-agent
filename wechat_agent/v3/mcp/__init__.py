"""Optional host-owned connector. No process, discovery or database setup until configured."""
from __future__ import annotations

from functools import partial

from .. import diagnostics, egress, share_review, vision
from ..contracts import Rejected, digest, encode
from ..documents import formats
from ..execution.tools import Policy, State, Tool, schema
from ..runtime import check_lease
from ..storage import capabilities
from . import approval, client
from .config import load_config
from .transport import Fault

_READ = Policy(external=True, timeout_s=15)
_WRITE = Policy(external=True, exclusive=True, timeout_s=15)


class Mount:
    def __init__(self, config):
        self.groups = load_config(config)
        self.handlers = (approval.HANDLER,) if any(not r.read_only for group in self.groups.values() for r in group) else ()

    def install(self, store):
        if self.handlers:
            with store.write() as db:
                db.execute(approval.SCHEMA)

    def bind(self, db, space, boundary, batch, writable):
        run = space.run
        routes = self.groups.get(run["s"])
        if not routes or not boundary.search or run["job"] or not run["request_key"].startswith("event:"):
            return None
        write = writable and run["revision"] == 1 and "mcp.write" in capabilities(db, run["s"], run["actor"])
        allowed = tuple(r for r in routes if r.read_only or write)
        return Session(db, space, boundary, batch, allowed) if allowed else None


class Session:
    def __init__(self, db, space, boundary, batch, routes):
        self.space, self.boundary, self.batch = space, boundary, batch
        self.turn, self.run = space.turn, space.run
        self.routes = routes
        self.authority = digest([r.fingerprint for r in routes])
        self.ticket, self.tools = None, []
        pending = approval.pending(db, self.run, space.turn.clock()) if any(not r.read_only for r in routes) else None
        for route in routes:
            invoke = partial(self.invoke, route)
            if route.read_only:
                self.tools.append(Tool(route.spec, invoke, _READ, bind_choices=True, authority=route.fingerprint,
                                       progress=lambda r: (r["data"]["text"],) if r.get("data") else ()))
            elif pending and pending["binding"] == route.fingerprint:
                self.ticket = pending["run"]
                spec = schema(route.name, "执行本人已明确确认的待办操作。沿用确认时的参数，不可更改。", {})
                self.tools.append(Tool(spec, invoke, _WRITE, bind_choices=True, serial=True,
                                       authority=digest(route.fingerprint, self.ticket)))
            else:
                batch.register(route.spec, partial(approval.plan, route, boundary, self.run))
        self.slots = [space.files.slot(f"external{i}") for i in range(client.MAX_PARTS)] if (
            space.files and space.files.can_send) else []

    def tracking(self):
        def restore(data):
            if data != {"binding": self.authority}:
                raise Rejected("missing_authorization")
        return State("external", lambda: {"binding": self.authority}, restore)

    def offer(self, observations):
        if not self.run.get("_private") and not any(o["result"].get("source") == "memory" for o in observations):
            yield from (t for t in self.tools if t.policy is _READ or not observations)

    def _guard(self, db, route):
        check_lease(db, self.run, self.turn.clock())
        if self.run.get("_private") or db.execute(
            "SELECT 1 FROM memory_lookups WHERE s=? AND run=?", self.space.key[:2]
        ).fetchone():
            raise Rejected("permission_denied")
        if not route.read_only:
            self.batch.actions.require(db, self.run, "external_proposal")
        if route not in self.turn.extension.groups.get(self.run["s"], ()):
            raise Rejected("access_changed")

    def invoke(self, route, args, timeout):
        def guard():
            with self.turn.store.read() as db:
                self._guard(db, route)

        if not route.read_only:
            with self.turn.store.write() as db:
                self._guard(db, route)
                args = approval.consume(db, self.run, route, self.ticket, self.turn.clock())
        result = client.call(route, args, timeout, guard, boundary=self.boundary)
        guard()
        reply = {"safe_code": result.code, "attempts": [diagnostics.attempt("mcp", result.code)]}
        if result.code != "ok":
            return reply
        if share_review.screen(self.turn, self.run, text=result.text):
            return {"safe_code": "policy_denied"}
        if result.text:
            reply["data"] = {"text": result.text, "truncated": result.clipped, "untrusted": True}
        if result.files:
            try:
                assets = self._publish(route, result.files)
            except (Rejected, Fault, OSError, ValueError) as exc:
                code = diagnostics.code(str(exc)) if isinstance(exc, (Rejected, Fault)) else "media_unavailable"
                if code == "unknown":
                    code = "media_unavailable"
                reply["gaps"] = [{"safe_code": code}]
                if not result.text:
                    reply["safe_code"] = code
            else:
                reply.update(assets=assets, asset_ids=[item["asset_id"] for item in assets])
        return reply

    def _publish(self, route, files):
        available = [slot for slot in self.slots if not slot.handles]
        if len(available) < len(files):
            raise Rejected("budget_exhausted" if self.slots else "permission_denied")
        validated = []
        for ext, raw in files:
            if ext in formats.MIME:
                doc = formats.inspect(ext, raw)
                data = encode(doc.content)
                client.reject_secrets(data.encode(), route.server.secrets)
                # Overlap field boundaries but keep pattern matching bounded on very long document tokens.
                chunks = (data[start:start+1280] for start in range(0, len(data), 1024))
                if any(egress.redact(c) != c for c in chunks) or share_review.screen(self.turn, self.run, text=data):
                    raise Rejected("policy_denied")
                validated.append((ext, raw, raw))
            else:
                if not self.turn.native_read.image_in:
                    raise Rejected("image_input_unavailable")
                image = self.space.files.validate(ext, raw)
                if share_review.review(self.turn, self.run, [{"ordinal": len(validated)+1}],
                                       images=[vision.image_part(image[2])], visual_sources=("image",)):
                    raise Rejected("policy_denied")
                validated.append(image)
        return [slot.publish(item) for slot, item in zip(available, validated)]
