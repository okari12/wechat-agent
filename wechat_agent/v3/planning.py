"""Build a bounded, authorized view for the model. No model-selected identity or target."""
from __future__ import annotations

from dataclasses import dataclass
import json

from . import clues, conversation, jobs, media, scheduled, share_sources, stickers, voice
from .calendar import display
from .contracts import Rejected, encode
from .hooks import Hint, Hook
from .reporting import previous
from .reports import clean
from .runtime import check_lease, inputs
from .storage import trace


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


def prepare(db, run, registry):
    s, actor = run["s"], run["actor"]
    events = inputs(db, run)
    requests = tuple(e["body"] for e in events)
    if sum(map(len, requests)) > 2000:
        raise Rejected("input_budget")
    available, grants = registry.visible(db, run)
    candidates = jobs.owned(db, s, actor) if "schedules" in available else []
    hints = []
    if "group_insights" in available:
        ref = next((e["reply_to"] for e in reversed(events) if e["reply_to"]), "")
        last = previous(db, run, ref, pending=True)
        if last:
            report = json.loads(last["data"])
            status = "等待送达" if last["state"] != "confirmed" else "已送达"
            hints.append(Hint("last_report", f"{display(report['start'])} 至 {display(report['end'])} 前，{status}"))
    context = {
        "request": clean(requests[-1], 2000), "now": display(run["anchor"]),
        "earlier": [clean(text, 2000) for text in requests[:-1]],
        "grants": sorted(grants),
        "jobs": [{"ref": j.ref, "task": clean(j.text) or j.period or j.rule.get("topic"), "rule": j.rule, "focus": j.focus,
                  "format": j.format,
                  "next": display(j.next_at) if j.next_at > 0 else None, "state": j.state} for j in candidates],
    }
    if "voice_input" in available:
        context["quoted_voice"] = bool(voice.quoted(db, run, events[-1]["reply_to"]))
    if "vision" in available:
        context["image_hints"] = media.hints(db, run, events, grants)
    if "stickers" in available:
        context["sticker_labels"] = list(stickers.collection(db, s))
    if "shares" in available:
        origin, choices = share_sources.candidates(db, run, events, grants)
        context["share"] = {"origin": origin, "count": len(choices)}
    if ("dialogue" in available and run["request_key"].startswith("event:") and len(events) == 1
            and not events[0]["reply_to"] and not candidates and not hints
            and "[已隐藏]" not in context["request"] and not context.get("image_hints", {}).get("count")
            and not context.get("share", {}).get("count")):
        style = conversation.direct_style(db, run)
        if style:
            context["answer_style"] = style
    return Prepared(context, available, tuple(hints), requests)


def decide(turn, run, registry, kernel, hooks):
    if run["decision"]:
        return json.loads(run["decision"])
    s = run["s"]
    with turn.store.read() as db:
        check_lease(db, run, turn.clock())
        if run["job"]:
            return scheduled.request(db, run)
        prepared = prepare(db, run, registry)
    context = prepared.context
    if "archive" in prepared.available:
        terms = clues.obtain(turn, run, context["request"])
        if terms:
            context.pop("answer_style", None)
            context["recall_terms"] = terms
    result = hooks.enrich(context["request"], prepared.sources,
                               timeout=(run["until_ms"] - turn.clock()) / 1000)
    if result.selected:
        context["hints"] = {hint.key: hint.value for hint in result.selected}
    if result.issues:
        with turn.store.write() as db:
            for name, code in result.issues:
                trace(db, s, run["id"], "context.enrich", f"{name}.{code}", turn.clock())

    style = context.pop("answer_style", None)

    def request(stage, instructions, data):
        return turn.infer(run, stage, instructions, {**data, "answer_style": style} if style else data)

    def expand(name):
        nonlocal style
        style = None
        read = registry.expansions.get(name)
        if read:
            with turn.store.read() as db:
                check_lease(db, run, turn.clock())
                return read(db, run)
        return None

    decision = kernel.decide(context, prepared.available, request, expand=expand)
    prepared.validate(decision.value)
    if decision.value["action"] == "answer" and "text" in decision.value:
        if (not style or decision.mounted != ("dialogue",)
                or set(decision.value) != {"action", "text"}):
            raise Rejected("invalid_arguments")
        decision.value["text"] = conversation.wechat_text(decision.value["text"])
    with turn.store.write() as db:
        check_lease(db, run, turn.clock())
        db.execute("UPDATE runs SET decision=? WHERE s=? AND id=?",
                   (encode(decision.value), s, run["id"]))
        for name in decision.mounted:
            trace(db, s, run["id"], "skill", name, turn.clock())
    return decision.value
