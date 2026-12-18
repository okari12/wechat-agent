"""Services available to one turn. The only model path owns the lease and the budget."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .budget import Budget
from .contracts import Rejected
from .providers import failure_code
from . import metering, quota
from .runtime import check_lease
from .storage import Store, trace


@dataclass(frozen=True)
class Turn:
    store: Store
    clock: Callable[[], int]
    provider: object
    budget: Budget
    renderer: Callable
    web: object | None
    speech: object | None

    def infer(self, run, stage, instructions, context, *, timeout_s=30.0, images=()):
        payload, units = self.budget.fit(stage, instructions, context, image_count=len(images))
        if images:
            payload = [{"type": "text", "text": payload}, *images]
        s, rid = run["s"], run["id"]
        with self.store.write() as db:
            now = self.clock()
            current = check_lease(db, run, now)
            quota.reserve(db, current, now, self.budget, units)
            ticket = metering.reserve(db, s, rid, stage, now, self.budget, units, self.provider)
            db.execute("UPDATE runs SET model_calls=model_calls+1 WHERE s=? AND id=?", (s, rid))
            trace(db, s, rid, stage, "model_started", now)
        try:
            # Providers handle safe connection retries. A read timeout may already be billable.
            response = self.provider.chat(
                instructions=instructions, messages=[{"role": "user", "content": payload}],
                tools=(), timeout_s=min(30, timeout_s, (current["until_ms"] - now) / 1000),
            )
        except Exception as exc:
            with self.store.write() as db:
                code = failure_code(exc)
                metering.fail(db, ticket, exc, code)
                trace(db, s, rid, stage, code, self.clock())
            raise Rejected("model_unavailable") from None
        done = getattr(response, "finish_reason", "stop") == "stop"
        lost = None
        with self.store.write() as db:
            tokens = metering.finish(db, ticket, self.budget.rates, response)
            trace(db, s, rid, stage, "model_finished" if done else "model_incomplete", self.clock(), *tokens)
            try:
                check_lease(db, run, self.clock())
            except Rejected as exc:
                # Commit usage even when cancellation, a revision or lease loss invalidated the answer.
                lost = exc
        if lost:
            raise lost
        if not done:
            raise Rejected("model_unavailable")
        if getattr(response, "tool_calls", ()):
            raise Rejected("invalid_output")
        return response.content
