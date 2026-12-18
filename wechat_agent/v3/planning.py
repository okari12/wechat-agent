"""Build a bounded, authorized view for the model. No model-selected identity or target."""
from __future__ import annotations

from dataclasses import dataclass
import json

from . import features, jobs, media, share_sources, stickers
from .calendar import display
from .contracts import Rejected
from .hooks import Hint, Hook
from .reporting import previous
from .reports import clean
from .runtime import inputs
from .storage import capabilities, policy


def _report_hint(view):
    return tuple(h.key for h in view.sources if h.key == "last_report")


DEFAULT_HOOKS = (Hook("recent_report", _report_hint),)


@dataclass(frozen=True)
class Prepared:
    context: dict
    available: set[str]
    sources: tuple[Hint, ...]
    requests: tuple[str, ...]

    def validate(self, value):
        trigger = value.get("trigger")
        if value["action"] == "create" and isinstance(trigger, dict) and trigger.get("kind") == "event":
            topic = trigger.get("topic")
            if not isinstance(topic, str) or not any(topic in source for source in self.requests):
                raise Rejected("invalid_topic")
        if value["action"] == "create" and "text" in value:
            body = value["text"]
            if (not isinstance(body, str) or clean(body, 200) != body
                    or not any(body in source for source in self.requests)):
                raise Rejected("invalid_reminder")
        if value["action"] in jobs.JOB_ACTIONS and "ref" in value and value["ref"] not in [candidate["ref"] for candidate in self.context["jobs"]]:
            raise Rejected("stale_job")


def prepare(db, run):
    s, actor = run["s"], run["actor"]
    events = inputs(db, run)
    requests = tuple(e["body"] for e in events)
    if sum(map(len, requests)) > 2000:
        raise Rejected("input_budget")
    switches = features.flags(db, s)
    candidates = jobs.owned(db, s, actor) if switches.get("schedules", True) else []
    available = {"memory", "dialogue", "schedules"}
    hints = []
    grants = capabilities(db, s, actor)
    group = policy(db, s)["kind"] == "group"
    if group and "memory.manage" in grants:
        available.add("group_notes")
    if group and "history.read" in grants:
        available.update(("group_insights", "archive", "quotes"))
        if "quotes.manage" in grants:
            available.add("quote_management")
        ref = next((e["reply_to"] for e in reversed(events) if e["reply_to"]), "")
        last = previous(db, run, ref, pending=True) if switches.get("group_insights", True) else None
        if last:
            report = json.loads(last["data"])
            status = "等待送达" if last["state"] != "confirmed" else "已送达"
            hints.append(Hint("last_report", f"{display(report['start'])} 至 {display(report['end'])} 前，{status}"))
    context = {
        "request": clean(requests[-1], 2000), "now": display(run["anchor"]),
        "earlier": [clean(text, 2000) for text in requests[:-1]],
        "grants": sorted(grants),
        "jobs": [{"ref": j.ref, "task": clean(j.text) or j.period or j.rule.get("topic"), "rule": j.rule, "focus": j.focus,
                  "next": display(j.next_at) if j.next_at > 0 else None, "state": j.state} for j in candidates],
    }
    if "media.read" in grants and media.enabled(db, s) and switches.get("vision", True):
        available.add("vision")
        if "archive" in available:
            available.add("image_history")
        context["image_hints"] = media.hints(db, run, events, grants)
    if media.enabled(db, s) and switches.get("stickers", True):
        available.add("stickers")
        context["sticker_labels"] = list(stickers.collection(db, s))
    web = share_sources.settings(db, s)
    if web and "links.read" in grants and switches.get("shares", True):
        available.add("shares")
        origin, choices = share_sources.candidates(db, run, events, grants)
        context["share"] = {"origin": origin, "count": len(choices)}
    if web and web["search"] and "web.search" in grants:
        available.add("search")
    available.update(features.OPTIONAL)
    available = {name for name in available if switches.get(name, name not in features.OPTIONAL)}
    return Prepared(context, available, tuple(hints), requests)
