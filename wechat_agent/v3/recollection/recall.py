"""An explicit self-count never grants access to the general archive."""

from __future__ import annotations

from ..activity.view import ActivityHistory
from ..context import scene
from ..contracts import Rejected
from ..execution.tools import State, Tool, schema
from ..persistence.runtime import check_lease
from .sources import Sources


def _catalog(sources, allowed=("chat",)):
    fields = {
        "query": {"type": "string", "minLength": 1, "maxLength": 64, "description": "本地关键词，可换词。"},
        "collections": {
            "type": "array",
            "items": {"type": "string", "enum": list(allowed)},
            "minItems": 1,
            "maxItems": 1,
            "description": "选一个来源，默认群聊。",
            "uniqueItems": True,
        },
    }
    if "memory" in allowed:
        fields["drawer"] = {"type": "string", "description": "仅查本人记录时用。玩笑只接梗，暂定需说明未确认。", "enum": ["fact", "tentative", "meme"]}
        fields["slots"] = {"type": "array", "items": {"type": "string"}, "maxItems": 10, "description": "仅查本人记录时指定字段。"}
    if "chat" in allowed:
        fields.update(
            window={
                "type": "object",
                "description": "群聊日期，北京时间 YYYY-MM-DD。",
                "properties": {k: {"type": "string", "maxLength": 10, "description": label} for k, label in
                               (("start", "起始日（含）。"), ("end", "结束日（含）。"))},
                "additionalProperties": False,
            },
            speaker={"type": "string", "maxLength": 36, "description": "发言人，可填我。"},
        )
        handles = [*sources.refs, *sources.pages]
        if handles:
            fields["cursor"] = {"type": "string", "enum": handles, "description": "续页游标或回查原话的 ref，首次省略。"}
    return schema(
        "recall",
        "查本会话历史或本人记录，返回原话、引用或游标。仅含本地记录，不查公开资料。",
        fields,
        optional=tuple(fields)
        if "chat" not in allowed or "cursor" in fields or "memory" in allowed
        else set(fields) - {"query"},
    )


def _selection(args, default):
    collections = args.get("collections", [default])
    query = args.get("query", "")
    if (type(collections) is not list or len(collections) != 1 or not isinstance(collections[0], str)
            or not isinstance(query, str) or len(query) > 64):
        raise Rejected("invalid_arguments")
    return collections


class Recall:
    def __init__(self, turn, run, actions, history, notes=None, *, chat=True, search=False):
        self.notes, self.chat, self.search = notes, chat, search
        self.turn, self.run, self.actions, self.history = turn, run, actions, history
        self.sources = Sources(run, turn.history_encoder)
        self.guided_at = None

    def tracking(self):
        return State("recall", self.sources.dump, self.sources.restore)

    def invoke(self, args, timeout):
        selected = _selection(args, "chat")
        if self.notes and selected in (["memory"], ["decisions"]):
            self.search = False
            return self.notes.invoke(args, timeout)
        if not self.chat:
            raise Rejected("permission_denied")
        with self.turn.store.read() as db:
            now = self.turn.clock()
            exchange = check_lease(db, self.run, now)["model_calls"]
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
            reply = scene.recall(db, self.run, data, self.sources)
            # All lookups from the same model reply must expose identical empty results.
            if self.search and reply["safe_code"] == "empty_result" and self.guided_at in (None, exchange):
                self.guided_at = exchange
                reply["hint"] = "这里只查了本群。查公开信息请换用公开关键词核对其他获准来源，不外传群聊内容。"
            return reply

    def offer(self, observations):
        kind = "activity" if isinstance(self.history, ActivityHistory) else "self" if self.history else "chat"
        allowed = (kind,) if self.chat else ()
        if self.notes:
            allowed += ("memory", "decisions")
        yield Tool(
            _catalog(self.sources, allowed),
            self.invoke,
            progress=_material,
            lookup="local" if self.chat and self.search and not self.history else None,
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
