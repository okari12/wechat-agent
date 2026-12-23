"""Revision-bound working memory. No model transcript or provider continuation is checkpointed."""

from __future__ import annotations

import json

from ..activity import diagnostics
from ..contracts import Rejected, digest, encode
from ..persistence.runtime import (
    Deferred,
    check_lease,
    finish_run,
    read_deadline,
    renew_step,
    reserve_work,
    trace,
)
from ..policy import quota
from .tools import LOCAL_CHANGE, REMOTE_READ, STAGE, State, Tool, Toolset, argument_hint

MAX_TOOLS = 10
MAX_CHECKPOINT_BYTES = 512 * 1024


def milestone(reply):
    """Only persist a closed label for material returned by a successful, completed step."""
    if reply.get("safe_code") != "ok" or "source" in reply:
        return ""
    if reply.get("value") is not None:
        return "computed"
    if reply.get("preview") or reply.get("checked_file"):
        return "previewed"
    if reply.get("asset_ids"):
        return "prepared"
    if any(isinstance(row, dict) and row.get("text") for row in reply.get("items") or ()):
        return "material"
    data = reply.get("data")
    if isinstance(data, dict) and (data.get("text") or data.get("data")):
        return "material"
    return ""


class Task:
    def __init__(self, turn, run, tools: Toolset, lane):
        self.turn, self.run, self.tools = turn, run, tools
        self.turn_lane = lane
        self.lane = lane or run["read"].get("lane", "chat")
        self.started = run["read"]["started"]
        self.deadline = read_deadline(run)
        self.used = run["read"]["tools"]
        key = digest("steps-v2", run["s"], run["id"], run["revision"], run["actor"], run["read"]["connection"], tools.authority)
        raw = run["read"]["checkpoint"]
        if raw:
            self.state = json.loads(raw)
            if self.state.get("key") != key:
                raise Rejected("service_unavailable")
            tools.restore(self.state.pop("extensions"))
            tools.synchronize(self.observed)
        else:
            self.state = {
                "key": key,
                "seen": [],
                "coverage": [],
                "stall": 0,
                "observed": [],
                "pending": [],
            }

    def resume_budget(self):
        """Do not start more paid work if the remaining reply budget disappeared during suspension."""
        budget, run = self.turn.budget, self.run
        if not (run["read"].get("heavy") and run["read"]["checkpoint"]):
            return
        with self.turn.store.read() as db:
            now = self.turn.clock()
            used = check_lease(db, run, now)["model_calls"]
            if (quota.remaining(db, run["s"], now, budget, used, run=run) <= 0
                    or quota.headroom(db, run, budget) < budget.reserve):
                raise Rejected("budget_exhausted")

    @property
    def observed(self):
        return self.state["observed"]

    def gain(self, changes):
        st = self.state
        for change in changes:
            key = digest(change)
            if key not in st["coverage"]:
                st["coverage"].append(key)
                st["gained"] = True

    def note(self, name, reply):
        """Count distinct material, not a new call ID, a changed error string or another attempt."""
        st = self.state
        self.gain((x.get("text", ""), x.get("coverage", "")) for x in reply.get("items", ()))
        if st["stall"] < 2 or reply["safe_code"] == "ok":
            self.gain((k, reply[k]) for k in ("cursor", "preview", "value", "proposal") if k in reply)
        if "value" not in reply:
            self.gain(("asset", key) for key in reply.get("asset_ids", ()))
        if st["stall"] >= 2 and "staged" in reply:
            st["text_only"] = True
        if "staged" in reply and st.get("staged", []) != reply["staged"]:
            st["staged"] = reply["staged"]
            st["gained"] = True
        self.observed.append({"tool": name, "result": reply})
        if not st["pending"]:
            st["stall"] = 0 if st["gained"] else st["stall"] + 1
            if st["gained"]:
                st["idle_from"] = len(self.observed)

    def alternate(self, offered):
        """Two empty local batches may try a fresh read channel, then refine one actual miss."""
        st, rows = self.state, self.observed
        public = {n: t for n, t in offered.items() if t.lookup == "public" and t.policy is REMOTE_READ}
        if not public or st["stall"] not in (2, 3):
            return {}
        if st["stall"] == 3:
            last = rows[-1]
            result = last["result"]
            if (st.get("switch_at") == len(rows) - 1 and last["tool"] in public
                    and result["safe_code"] == "empty_result" and result.get("attempts")):
                return public
            return {}
        local = {n for n, t in offered.items() if t.lookup == "local"}
        idle = rows[st.get("idle_from", 0):]
        if ("switch_at" in st or any(o["tool"] in public for o in rows)
                or not idle or any(o["tool"] not in local or o["result"]["safe_code"] != "empty_result"
                                   or "source" in o["result"] for o in idle)):
            return {}
        st["switch_at"] = len(rows)
        return public

    def save(self, count=0, *, wake=None, recorded=False, elapsed=0, split=False, promote=False):
        self.tools.synchronize(self.observed)
        raw = encode(dict(self.state, extensions=self.tools.snapshot()))
        if len(raw.encode()) > MAX_CHECKPOINT_BYTES:
            raise Rejected("checkpoint_limit")
        with self.turn.store.write() as db:
            now = self.turn.clock()
            renew_step(db, self.run, now)
            if now >= self.deadline:
                raise Rejected("budget_exhausted")
            if promote:
                if not reserve_work(db, self.run, now, self.turn.budget.heavy_ms):
                    wake = now
                self.deadline = read_deadline(self.run)
            key = self.run["s"], self.run["id"]
            if not db.execute(
                "UPDATE read_runs SET tools=tools+?,checkpoint=?,lane=? WHERE s=? AND run=? AND tools=?",
                (count, raw, self.lane, *key, self.used),
            ).rowcount:
                raise Rejected("lease_lost")
            db.execute(
                "DELETE FROM pending_exchanges WHERE s=? AND run=? AND revision=?",
                (*key, self.run["revision"]),
            )
            if recorded:
                last = self.observed[-1]
                diagnostics.record(db, self.run, len(self.observed), last["tool"], last["result"])
                trace(db, *key, "tool", "observed", now, detail={
                    "step": len(self.observed), "revision": self.run["revision"], "ms": elapsed,
                    "tool": "mcp" if last["tool"].startswith("mcp_") else last["tool"],
                    "safe_code": diagnostics.code(last["result"].get("safe_code")),
                })
                if stage := milestone(last["result"]):
                    db.execute("UPDATE task_work SET stage=? WHERE s=? AND run=?", (stage, *key))
            if stop := self.state.get("stopped"):
                for offset, field in enumerate(("gap", "missing", "transfer_gap"), 1):
                    if (reason := stop[field]) and not any(o["result"]["safe_code"] == reason for o in self.observed):
                        diagnostics.record(db, self.run, len(self.observed) + offset, "runner", {"safe_code": reason})
            if split:
                trace(db, *key, "exchange", "split_required", now)
            if wake is not None:
                finish_run(db, self.run, "queued", "waiting_read", now)
                db.execute("UPDATE runs SET ready=? WHERE s=? AND id=?", (wake, *key))
        self.used += count
        if wake is not None:
            raise Deferred()


class Batch:
    """Ordered local changes. Checkpoints store the bound previews, never a commit permission."""

    def __init__(self, turn, run, actions):
        self.turn, self.run, self.actions = turn, run, actions
        self.items, self.error, self.plugins = [], "", {}

    def register(self, spec, compute, *, local=False, guide=None):
        self.plugins[spec["function"]["name"]] = spec, compute, local, guide

    @property
    def closing(self):
        return bool(self.items and not self.plugins[self.items[0]["tool"]][2])

    def offer(self, observations):
        for name, (spec, _, local, _) in self.plugins.items():
            if not self.items or local:
                yield Tool(spec, lambda a, t, n=name: self.stage(n, a), LOCAL_CHANGE if local else STAGE,
                           progress=lambda r: (("count", r["count"]),) if "count" in r else ())

    def tracking(self):
        def restore(data):
            if any(i["tool"] not in self.plugins for i in data["items"]):
                raise Rejected("missing_authorization")
            self.items[:], self.error = data["items"], data["error"]
        return State("batch", lambda: {"items": self.items, "error": self.error}, restore)

    def pending(self):
        return [a for entry in self.items for a in entry["effects"]]

    def _validate(self, db, now, name, args, prior):
        effects = self.plugins[name][1](db, now, args, prior)
        count = sum(len(effect.get("plan", [effect])) for effect in prior + effects)
        if not effects or count > 8:
            raise Rejected("batch_limit")
        for effect in effects:
            self.actions.require(db, self.run, effect["action"])
            if effect in prior or effect.get("ref") and any(p.get("ref") == effect["ref"] for p in prior):
                raise Rejected("duplicate_change")
        return effects, count

    def stage(self, name, args):
        try:
            with self.turn.store.read() as db:
                check_lease(db, self.run, now := self.turn.clock())
                effects, count = self._validate(db, now, name, args, self.pending())
        except Rejected as exc:
            if str(exc) == "invalid_skill":
                raise
            self.items.clear()
            self.error = str(exc)
            detail = argument_hint(self.plugins[name][0], args, exc.field) if exc.field or self.error == "invalid_arguments" else ""
            hint = detail or diagnostics.WHY.get(self.error, "")
            return {"safe_code": self.error, "proposal": "discarded", "hint": hint + "。整批未执行，可修正后重提，最多八项。"}
        extra = {"guide": guide(effects[0]["action"])} if (guide := self.plugins[name][3]) else {}
        self.error = ""
        self.items.append({"tool": name, "args": args, "effects": effects})
        return {"safe_code": "ok", "proposal": "pending_commit", "operation": effects[0]["action"],
                "count": count, "hint": "正文只写业务结论，变更状态由系统另附。", **extra}

    def checked(self, db, now):
        verified = []
        for item in self.items:
            effects, _ = self._validate(db, now, item["tool"], item["args"], verified)
            if effects != item["effects"]:
                raise Rejected("stale_fact")
            verified.extend(effects)
        if not verified or self.error:
            raise Rejected(self.error or "invalid_arguments")
        return verified[0] if len(verified) == 1 else verified

    def prepare(self):
        if self.closing:
            with self.turn.store.read() as db:
                verified = self.checked(db, self.turn.clock())
            return self.actions.prepare(self.turn, self.run, verified)
