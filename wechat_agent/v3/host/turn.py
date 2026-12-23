"""Services available to one turn. The only model path owns the lease and the budget."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from ..contracts import Rejected
from ..hosted.providers import NativeRead, failure_code
from ..persistence.runtime import check_lease, read_deadline, renew_step
from ..persistence.storage import Store, trace
from ..policy import metering, quota
from ..policy.budget import Budget


@dataclass(frozen=True)
class Turn:
    store: Store
    clock: Callable[[], int]
    provider: object
    budget: Budget
    renderer: Callable
    web: object | None
    speech: object | None
    native_read: NativeRead | None = None
    sandbox: object | None = None
    history_encoder: object | None = None
    illustrator: object | None = None
    context_hooks: object | None = None
    extension: object | None = None
    bundle_rooms: frozenset[str] = frozenset()
    video_analyzer: Callable | None = None

    def infer(self, run, stage, instructions, context, *, timeout_s=30.0, images=()):
        payload, units = self.budget.fit(stage, instructions, context, image_count=len(images))
        if images:
            payload = [{"type": "text", "text": payload}, *images]
        response = self._invoke(run, stage, instructions, [{"role": "user", "content": payload}],
                                (), units, timeout_s)
        return response.content

    def exchange(self, run, instructions, messages, tools, *, deadline, effort=None, serial=False):
        units = self.budget.exchange(instructions, messages, tools)
        return self._invoke(run, "exchange", instructions, messages, tools, units, 30,
                            deadline=deadline, effort=effort, serial=serial)

    def reserve(self, db, current, stage, now, units, *, budget=None, provider=None, fixed_nano=0, headroom=0,
                price_bound=None):
        """Count and preauthorize every inference in the same transaction as its usage ticket."""
        s, rid = current["s"], current["id"]
        budget = self.budget if budget is None else budget
        provider = self.provider if provider is None else provider
        quota.reserve(db, current, now, budget, units)
        ticket = metering.reserve(db, s, rid, stage, now, budget, price_bound or units, provider,
                                  fixed_nano=fixed_nano, headroom=headroom)
        db.execute("UPDATE runs SET model_calls=model_calls+1 WHERE s=? AND id=?", (s, rid))
        trace(db, s, rid, stage, "model_started", now)
        return ticket

    def _invoke(self, run, stage, instructions, messages, tools, units, timeout_s, *,
                deadline=None, effort=None, serial=False):
        s, rid = run["s"], run["id"]
        price = self.budget.price_bound(instructions, messages, tools, units)
        hold = units + self.budget.reserve
        if isinstance(run,dict) and run.get("read"):
            deadline = min(deadline or read_deadline(run),read_deadline(run))
        with self.store.write() as db:
            now = self.clock()
            current = renew_step(db, run, now)
            until = current["until_ms"] if deadline is None else min(current["until_ms"], deadline)
            if until <= now:
                raise Rejected("budget_exhausted")
            if stage == "review" and isinstance(run, dict) and run.get("read") and not quota.can_review(
                    db, current, now, self.budget, units=units):
                raise Rejected("budget_exhausted")
            ticket = self.reserve(db, current, stage, now, units, price_bound=price)
            if stage == "exchange" and run.get("read") and not db.execute(
                    "INSERT OR IGNORE INTO pending_exchanges VALUES(?,?,?,?)",
                    (s, rid, run["revision"], ticket)).rowcount:
                raise Rejected("result_unknown")
        detail = {
            "provider": getattr(self.provider, "protocol", None) or getattr(self.native_read, "protocol", None)
                        or type(self.provider).__name__,
            "model": getattr(self.provider, "meter_model", None) or getattr(self.provider, "model", None)
                     or getattr(self.native_read, "model", None),
        }
        started = self.clock()
        try:
            # Providers handle safe connection retries. A read timeout may already be billable.
            response = self.provider.chat(
                instructions=instructions, messages=messages, tools=tools,
                timeout_s=min(30, timeout_s, (until - now) / 1000),
                **metering.output_limits(self.budget, self.provider),
                **({"reasoning_effort": effort} if effort else {}),
                **({"parallel_tool_calls": False} if serial and
                   getattr(self.provider, "supports_serial_calls", False) else {}),
            )
        except Exception as exc:  # noqa: BLE001 - Meter provider failures and omit private error details.
            finished = self.clock()
            with self.store.write() as db:
                code = failure_code(exc)
                metering.fail(db, ticket, exc, code, token_hold=hold)
                trace(db, s, rid, stage, code, finished, detail=dict(detail, ms=max(0, finished - started)))
            raise Rejected("model_unavailable") from None
        finished = self.clock()
        detail["ms"] = max(0, finished - started)
        calls = getattr(response, "tool_calls", ())
        reason = getattr(response, "finish_reason", "stop")
        done = reason == ("tool_calls" if calls else "stop")
        lost = None
        with self.store.write() as db:
            tokens = metering.finish(db, ticket, self.budget.rates, response, token_hold=hold)
            trace(db, s, rid, stage, "model_finished" if done else "model_incomplete", finished,
                  tokens_in=tokens[0], tokens_out=tokens[1], detail=detail)
            try:
                check_lease(db, run, self.clock())
            except Rejected as exc:
                # Commit usage even when cancellation, a revision or lease loss invalidated the answer.
                lost = exc
        if lost:
            raise lost
        if (self.budget.rates.scope_daily_nano or self.budget.rates.global_daily_nano) and (
                tokens[1] > self.budget.reserve or tokens[0] > price or
                getattr(response, "raw_model", "") not in ("", self.budget.rates.model)):
            raise Rejected("cost_limit_exceeded")
        if deadline is not None and self.clock() >= deadline:
            raise Rejected("budget_exhausted")
        if (calls and not tools) or getattr(response, "hosted_calls", ()):
            raise Rejected("invalid_output")
        if not done:
            raise Rejected("model_unavailable")
        return response
