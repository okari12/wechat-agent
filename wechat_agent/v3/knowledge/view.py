"""Supply purpose-limited evidence. The model cannot widen the author, scope or drawer."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .. import features
from ..calendar import display
from ..contracts import MissingCapability, Rejected
from ..excerpts import clean
from ..recollection.scope import Timeline
from ..runtime import check_lease
from ..storage import policy
from . import aliases, ledger
from .purpose import Purpose

_MISSING = {
    "fact": "没有找到你在这里确认过的相关记录。",
    "decision": "本群还没有可核实的共同决定。",
    "meme": "我这里还没记下你确认过的梗，给我个提示？",
    "tentative": "没有查到还在有效期内的暂定计划。",
}
_STYLE = {"length": "usual_length", "order": "answer_order", "video_delivery": "video_delivery"}


def _track(db, run, rows):
    db.executemany(
        "INSERT OR IGNORE INTO memory_uses VALUES(?,?,?,?,?)",
        ((run["s"], run["id"], run["revision"], r["id"], r["revision"]) for r in rows),
    )


def style(db, run, now, *, connected=False):
    """Only typed presentation hints are automatic. No personal interest or anecdote leaks into style."""
    view = Timeline.bind(db, run)
    row = db.execute("SELECT defaults FROM group_options WHERE s=?", (view.s,)).fetchone()
    defaults = json.loads(row[0]) if row else {}
    hints = {_STYLE[k]: v for k, v in defaults.items() if v in ledger.PREFERENCES.get(k, ())}
    name = aliases.public_name(db, view, view.actor, personal=not connected)
    seen = []
    for r in ledger.records(db, view.s, view.actor, now, through=view.through):
        slot = r["slot"]
        if r["value"] in ledger.PREFERENCES.get(slot, ()):
            hints[_STYLE[slot]] = r["value"]
            seen.append(r)
        elif not connected and slot == "address" and (not name or name == r["value"]):
            name = r["value"]
            seen.append(r)
    if name:
        hints["member_name"] = name
    _track(db, run, seen)
    return hints


def bind(turn, run, event, actions, pending):
    """Disclosure is owner-bound. The model selects a collection and optional slots at read time."""
    body = event["body"]
    purpose = Purpose.of(body)
    if purpose.mode == "restricted" or event.get("parts") or event.get("binding"):
        return None
    return Notes(turn, run, actions, purpose.mode, pending, body)


@dataclass(frozen=True)
class Notes:
    turn: object
    run: dict
    actions: object
    mode: str
    pending: object
    request: str

    def invoke(self, args, timeout):
        shared = args.get("collections") == ["decisions"]
        slots = args.get("slots", [])
        if (
            args.keys() - {"collections", "slots", "query", "drawer"}
            or not isinstance(slots, list)
            or not all(isinstance(slot, str) for slot in slots)
        ):
            raise Rejected("invalid_arguments")
        run = self.run
        with self.turn.store.write() as db:
            now = self.turn.clock()
            check_lease(db, run, now)
            self.actions.require(db, run, "record_memory")
            if shared:
                if policy(db, run["s"])["kind"] != "group" or not features.allowed(db, run["s"], "group_notes"):
                    raise MissingCapability("feature_disabled", "group_notes")
                self.actions.require(db, run, "recall")
            visible = Timeline.bind(db, run)
            rows = ledger.records(db, visible.s, visible.actor, now, through=visible.through, shared=shared)
            changes = [d for d in self.pending() if d["shared"] == shared]
            hidden = {d["target"]["ref"] for d in changes if d["target"]}

            def allowed(slot):
                return not slots or slot in slots

            drawer = args.get("drawer", "fact")
            if drawer != "fact" and (shared or drawer not in ("tentative", "meme") or self.mode != "conversation"):
                raise Rejected("memory_forbidden")
            if drawer == "meme" and "梗" not in self.request:
                raise Rejected("memory_forbidden")
            evidence = [
                r
                for r in rows
                if r["at"] <= visible.end
                and r["drawer"] == drawer
                and r["ref"] not in hidden
                and allowed(r["slot"])
            ]
            _track(db, run, evidence)
            db.execute(
                "INSERT OR IGNORE INTO memory_lookups VALUES(?,?,?)", (visible.s, run["id"], run["revision"])
            )
            # The owner can identify an exact target for removal without disclosing a joke as fact.
            items = [
                {"slot": r["slot"], "ref": ledger.handle(run, r), "text": ""}
                for r in rows
                if r["drawer"] != drawer and slots == [r["slot"]] and r["ref"] not in hidden
            ]
            for r in evidence:
                item = {
                    "ref": ledger.handle(run, r),
                    "slot": r["slot"],
                    "text": r["value"],
                    "quote": clean(r["body"][r["start"] : r["stop"]], 120),
                    "at": display(r["at"]),
                    "speaker": aliases.public_name(db, visible, r["actor"])
                    or aliases.clean_name(r["author"], r["actor"])
                    or ("本人" if not shared else "群内确认人"),
                }
                if r.get("also"):
                    item["also_confirmed"] = [
                        {
                            "speaker": aliases.public_name(db, visible, actor)
                            or aliases.clean_name(name, actor)
                            or "群内确认人",
                            "at": display(at),
                        }
                        for actor, (name, at) in list(r["also"].items())[:4]
                    ]
                if r["expires_at"]:
                    item["expires_at"] = display(r["expires_at"])
                items.append(item)
            for change in changes:
                if "claim" in change:
                    claim = ledger.Fact(**change["claim"])
                    if drawer == claim.drawer and allowed(claim.slot):
                        items.append({"slot": claim.slot, "text": claim.value, "pending": True})
        return {
            "source": "memory",
            "category": "decision" if shared else drawer,
            "safe_code": "ok" if items else "empty_result",
            "items": items,
        }

    def assess(self, observations):
        read = next((o["result"] for o in reversed(observations) if o["result"].get("source") == "memory"), None)
        if read and not any(o["result"].get("items") for o in observations):
            return "", _MISSING[read["category"]]
        return "", ""

    def disclose(self, text, can_retry, observations):
        used = {o["result"].get("category") for o in observations if o["result"].get("source") == "memory"}
        if "tentative" in used and not re.search(
            "暂定|待定|还没定|还没(?:最终)?确定|未定|待确认|未确认|没确认", text
        ):
            return "这是当时的暂定想法，仍待确认。\n" + text[:1960]
        if "meme" in used and not re.search("开玩笑|梗|玩笑|逗乐", text):
            return "接个梗，" + text[:1995]
        return text
