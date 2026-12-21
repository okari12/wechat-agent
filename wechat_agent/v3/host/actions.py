"""Visibility, authority and the checked commit path for registered actions."""

from __future__ import annotations

from ..contracts import MissingCapability, Rejected
from ..execution.submission import Reply
from ..persistence.storage import capabilities, policy
from ..plugins import schedules
from ..policy import features
from ..scheduling import receipts as schedule_receipts
from ..web import sources as share_sources
from .catalog import HANDLERS
from .skills import Handler


class Registry:
    def __init__(self, handlers: tuple[Handler, ...] = HANDLERS, *, availability=None):
        self.availability = availability or {}
        self.handlers = {h.skill.name: h for h in handlers}
        self.actions = {a: h for h in handlers for a in h.skill.actions}
        if len(self.handlers) != len(handlers) or len(self.actions) != sum(
            len(h.skill.actions) for h in handlers
        ):
            raise ValueError("ambiguous_catalog")
        if any(not (h.prepare or h.change or h.native_only) for h in handlers):
            raise ValueError("invalid_handler")

    def _denial(self, db, s, handler, group, grants, switches):
        if handler.skill.name in ("memory", "group_notes") and switches.get(
            "grounded_memory"
        ):
            return "feature_disabled"
        names = (handler.skill.name, *handler.enabled_with)
        if (
            handler.group_only
            and not group
            or not all(switches.get(k, k not in features.OPTIONAL) for k in names)
            or handler.when
            and not handler.when(db, s)
        ):
            return "feature_disabled"
        if not all(k in grants for k in handler.requires):
            return "permission_denied"
        if not all(self.availability[k]() for k in names if k in self.availability):
            return "service_unavailable"
        return ""

    def visible(self, db, run):
        s = run["s"]
        group = policy(db, s)["kind"] == "group"
        switches = features.flags(db, s)
        grants = capabilities(db, s, run["actor"])
        bound = run.get("bound_task") if isinstance(run, dict) else None
        if bound:
            grants &= bound["grants"]
        native = isinstance(run, dict) and run.get("read")
        if native and share_sources.automatic(run):
            self.require(db, run, "answer")
            self.require(db, run, "web_fetch")
            return {"dialogue", "shares"}, grants & {"links.read", "links.media"}
        return {
            k
            for k, h in self.handlers.items()
            if (not bound or k in bound["skills"]) and (native or not h.native_only)
            and not self._denial(db, s, h, group, grants, switches)
        }, grants

    def require(self, db, run, action):
        if run["request_key"].startswith("follow:") and action not in (
            "answer",
            "web_fetch",
            "search",
        ):
            raise Rejected("missing_authorization")
        if action == "clarify":
            return
        h = self.actions.get(action)
        s = run["s"]
        grants = capabilities(db, s, run["actor"])
        if isinstance(run, dict) and (bound := run.get("bound_task")):
            if not h or h.skill.name not in bound["skills"] or action not in {"answer", "recall", "search", "web_fetch", "sandbox", "chart"}:
                raise Rejected("permission_denied")
            grants &= bound["grants"]
        if share_sources.automatic(run):
            settings = share_sources.settings(db, s)
            if action not in {"answer", "web_fetch"} or not settings or not settings["auto"] or not run.get("read"):
                raise Rejected("skill_disabled")
        if not h or h.native_only and not (isinstance(run, dict) and run.get("read")):
            raise Rejected("invalid_skill")
        if code := self._denial(
            db, s, h, policy(db, s)["kind"] == "group", grants, features.flags(db, s)
        ):
            raise MissingCapability(code, h.skill.name)

    def explain_missing(self, discard, db, run, name):
        bindings = {"web_search": "search", "schedule": "create", "memory": "record_memory"}
        if name in ("schedule", "memory"):
            discard()
        action = bindings.get(name, name)
        self.require(db, run, action)
        if name in bindings:
            raise MissingCapability("service_unavailable", self.actions[action].skill.name)

    def help(self, db, run):
        visible, grants = self.visible(db, run)
        examples = [
            line
            for k, h in self.handlers.items()
            if k in visible
            for line in h.examples
        ]
        for name, h in self.handlers.items():
            if name in visible and h.more_examples:
                examples.extend(h.more_examples(visible, grants))
        return "\n".join(
            ["可以直接和我聊，也可以这样说", *("· " + line for line in examples)]
        )

    def prepare(self, app, run, args):
        action = args["action"]
        if action == "clarify":
            if not args.get("reason"):
                raise Rejected("clarify")
            return None
        handler = self.actions[action]
        return handler.prepare(app, run, args) if handler.prepare else None

    def apply(self, db, run, args, now, prepared):
        if isinstance(args, list):
            if prepared or any(a["action"] not in {"record_memory", *schedules.JOB_ACTIONS} for a in args):
                raise Rejected("invalid_arguments")
            text = "\n".join(self.apply(db, run, a, now, None).text for a in args)
            schedule_receipts.seal(db, run, text)
            return Reply(text)
        action = args["action"]
        if action == "clarify":
            self.require(db, run, "cancel" if args.get("choices") else "list")
            return schedules.clarify(db, run, args, now)
        self.require(db, run, action)
        if action == "help":
            return Reply(self.help(db, run))
        handler = self.actions[action]
        if prepared is not None and handler.prepare is None:
            raise Rejected("invalid_output")
        reply = prepared if prepared is not None else handler.change(db, run, args, now)
        if reply.on_commit:
            reply.on_commit(db, run, now)
        if reply.report_id:
            db.execute(
                "UPDATE runs SET report_id=? WHERE s=? AND id=?",
                (reply.report_id, run["s"], run["id"]),
            )
        if reply.derived:
            db.execute(
                "INSERT INTO derived_outputs VALUES(?,?,?)",
                (run["s"], run["id"], action),
            )
        return reply
