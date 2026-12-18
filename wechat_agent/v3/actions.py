"""Action registry. Slow preparation happens before the short, checked commit."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from . import cloud, conversation, evidence, jobs, memory, quotes, shares, vision
from .agent import Skill
from .assets import render_image
from .contracts import Rejected
from .reporting import build_report
from .reports import as_text
from .skills import (ARCHIVE, DIALOGUE, IMAGE_HISTORY, MEMORY, QUOTES, QUOTE_MANAGEMENT, REPORTS,
                     SCHEDULES, SEARCH, SHARED_MEMORY, SHARES, VISION)


@dataclass(frozen=True)
class Reply:
    text: str = ""
    asset: str = ""
    report_id: str = ""
    derived: bool = False


@dataclass(frozen=True)
class Handler:
    skill: Skill
    prepare: Callable | None = None
    change: Callable | None = None
    expand: Callable | None = None


def _history(app, run, args):
    if args["action"] == "wordcloud":
        text, image = cloud.build(app, run, args)
        try:
            path = render_image(app.store.root, image) if image else ""
        except (ImportError, OSError, ValueError):
            path = ""
        return Reply(text, asset=path, derived=True)
    return Reply(evidence.read(app, run, args), derived=True)


def _share(app, run, args):
    return Reply(shares.read(app, run, args), derived=True)


def _inspect(app, run, args):
    if args["action"] == "image_history":
        return Reply(vision.history(app, run, args), derived=True)
    return Reply(vision.read(app, run, args), derived=True)


def _report(app, run, args):
    report, rid = build_report(app.store, app.clock, app._infer, run, args)
    text = as_text(report)
    if report["total"] and (args["action"] == "render" or args.get("format") == "image"):
        try:
            payload = app.renderer(report, args.get("theme", "paper"))
            return Reply(asset=render_image(app.store.root, payload), report_id=rid)
        except (OSError, ImportError, ValueError):
            text = "长图暂时无法生成，先发文字版。\n" + text
    return Reply(text=text, report_id=rid)


def _schedule(db, run, args, now):
    return Reply(jobs.change(db, run["s"], run["actor"], args, now))


def _quotes(db, run, args, now):
    return Reply(quotes.handle(db, run, args, now), derived=args["action"] != "remove_quote")


def _memory(db, run, args, now):
    return Reply(memory.change(db, run, args, now), derived=args["action"] == "memories")


def _dialogue(app, run, args):
    if set(args) != {"action"}:
        raise Rejected("invalid_arguments")
    if args["action"] == "answer":
        return Reply(conversation.answer(app, run), derived=True)
    return None


def _control(db, run, args, now):
    if args["action"] == "help":
        return Reply(conversation.help_text(db, run))
    if args["action"] == "reset":
        return Reply(conversation.reset(db, run))
    raise Rejected("invalid_arguments")


HANDLERS = (
    Handler(DIALOGUE, prepare=_dialogue, change=_control),
    Handler(SHARES, prepare=_share),
    Handler(SEARCH, prepare=_share),
    Handler(VISION, prepare=_inspect),
    Handler(IMAGE_HISTORY, prepare=_inspect),
    Handler(REPORTS, prepare=_report),
    Handler(ARCHIVE, prepare=_history),
    Handler(QUOTES, change=_quotes),
    Handler(QUOTE_MANAGEMENT, change=_quotes),
    Handler(SCHEDULES, change=_schedule),
    Handler(MEMORY, change=_memory, expand=lambda db, run: memory.candidates(db, run, shared=False)),
    Handler(SHARED_MEMORY, change=_memory, expand=lambda db, run: memory.candidates(db, run, shared=True)),
)


class Registry:
    def __init__(self, handlers=HANDLERS):
        self.skills = tuple(handler.skill for handler in handlers)
        self.actions = {a: h for h in handlers for a in h.skill.actions}
        self.expansions = {h.skill.name: h.expand for h in handlers if h.expand}
        if any(not (h.prepare or h.change) for h in handlers):
            raise ValueError("invalid_handler")

    def prepare(self, app, run, args):
        action = args["action"]
        if action == "clarify":
            if not args.get("reason"):
                raise Rejected("clarify")
            return None
        handler = self.actions[action]
        return handler.prepare(app, run, args) if handler.prepare else None

    def apply(self, db, run, args, now, prepared):
        action = args["action"]
        if action == "clarify":
            candidates = jobs.change(db, run["s"], run["actor"], {"action": "list"}, now)
            return Reply("你想改哪一条？可以告诉我编号。\n" + candidates)
        reply = prepared or self.actions[action].change(db, run, args, now)
        if reply.report_id:
            db.execute("UPDATE runs SET report_id=? WHERE s=? AND id=?", (reply.report_id, run["s"], run["id"]))
        if reply.derived:
            db.execute("INSERT INTO derived_outputs VALUES(?,?,?)", (run["s"], run["id"], action))
        return reply
