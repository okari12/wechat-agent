"""An explicit self-count never grants access to the general archive."""

from __future__ import annotations

from . import scene
from .activity.view import ActivityHistory
from .contracts import Rejected
from .execution.tools import State, Tool, schema
from .recollection.sources import Sources
from .runtime import check_lease


def _catalog(sources, allowed=("chat",)):
    fields = {
        "query": {"type": "string", "minLength": 1, "maxLength": 64},
        "collections": {
            "type": "array",
            "items": {"type": "string", "enum": list(allowed)},
            "minItems": 1,
            "maxItems": len(allowed),
            "uniqueItems": True,
        },
    }
    if "memory" in allowed:
        fields["drawer"] = {"type": "string", "enum": ["fact", "tentative", "meme"]}
        fields["slots"] = {"type": "array", "items": {"type": "string"}, "maxItems": 10}
    if "chat" in allowed:
        fields.update(
            window={
                "type": "object",
                "properties": {name: {"type": "string", "maxLength": 10} for name in ("start", "end")},
                "additionalProperties": False,
            },
            speaker={"type": "string", "maxLength": 36},
        )
        handles = [*sources.refs, *sources.pages]
        if handles:
            fields["cursor"] = {"type": "string", "enum": handles}
    return schema(
        "recall",
        "memory 查本人记录与本轮暂存，slots 可选字段，decisions 查群决议。仅接梗可用玩笑，暂定需说明未确认。query 可改词，window 按北京时间起止日 YYYY-MM-DD，speaker 可填我。cursor 翻页或传结果 ref 回查原话。",
        fields,
        optional=tuple(fields)
        if "chat" not in allowed or "cursor" in fields or "memory" in allowed
        else set(fields) - {"query"},
    )


def _selection(args, default):
    collections = args.get("collections", [default])
    if (
        type(collections) is not list
        or not collections
        or not all(isinstance(x, str) for x in collections)
        or len(set(collections)) != len(collections)
    ):
        raise Rejected("invalid_arguments")
    query = args.get("query", "")
    if not isinstance(query, str) or len(query) > 64:
        raise Rejected("invalid_arguments")
    return collections


class Recall:
    def __init__(self, turn, run, actions, history, notes=None, *, chat=True):
        self.notes, self.chat = notes, chat
        self.turn, self.run, self.actions, self.history = turn, run, actions, history
        self.sources = Sources(run, turn.history_encoder)

    def tracking(self):
        return State("recall", self.sources.dump, self.sources.restore)

    def invoke(self, args, timeout):
        selected = _selection(args, "chat")
        if self.notes and selected in (["memory"], ["decisions"]):
            return self.notes.invoke(args, timeout)
        if not self.chat:
            raise Rejected("permission_denied")
        with self.turn.store.read() as db:
            now = self.turn.clock()
            check_lease(db, self.run, now)
            self.actions.require(db, self.run, "recall")
            if self.history:
                kind = "activity" if isinstance(self.history, ActivityHistory) else "self"
                if _selection(args, kind) != [kind] or args.keys() - {"query", "collections"}:
                    raise Rejected("invalid_arguments")
                if kind == "activity":
                    return self.history.invoke(db, self.run, now, {"source": kind})
                return scene.recall(db, self.run, {"source": "self", "days": self.history.days}, self.sources)
            if selected != ["chat"] or args.keys() - {
                "query",
                "collections",
                "window",
                "cursor",
                "speaker",
            }:
                raise Rejected("invalid_arguments")
            data = {"source": "chat"}
            if "cursor" in args:
                token = args["cursor"]
                if not isinstance(token, str) or args.keys() - {"collections", "cursor"}:
                    raise Rejected("invalid_arguments")
                data["ref" if token in self.sources.refs else "cursor"] = token
            else:
                window = args.get("window", {})
                if type(window) is not dict or window.keys() - {"start", "end"}:
                    raise Rejected("invalid_arguments")
                data.update(window)
                data.update({k: args[k] for k in ("query", "speaker") if k in args})
            return scene.recall(db, self.run, data, self.sources)

    def offer(self, observations):
        kind = "activity" if isinstance(self.history, ActivityHistory) else "self" if self.history else "chat"
        allowed = (kind,) if self.chat else ()
        if self.notes:
            allowed += ("memory", "decisions")
        yield Tool(
            _catalog(self.sources, allowed),
            self.invoke,
            progress=_material,
            bind_choices=True,
            canonical=lambda args: (
                (args, len(observations)) if self.notes and args.get("collections") == ["memory"] else args
            ),
            version=4,
        )


def _material(reply):
    if reply.get("source") == "memory":
        yield from (("note", item.get("ref"), item["text"]) for item in reply["items"])
        return
    yield from ((k, reply[k]) for k in ("self_lines", "self_count", "activity") if k in reply)
    yield from (("source", item["member"], item["at"], item["text"]) for item in reply.get("items", ()))
