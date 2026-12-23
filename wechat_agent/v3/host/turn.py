"""Services available to one turn. The only model path owns the lease and the budget."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

from ..contracts import Rejected, encode
from ..hosted.providers import NativeRead, failure_code
from ..persistence.runtime import check_lease, read_deadline, renew_step
from ..persistence.storage import Store, trace
from ..policy import egress, metering, quota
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
    fast_provider: object | None = None

    def fast_infer(self, run, stage, instructions, context, *, timeout_s=6.0, max_tokens=200, guard=None,
                   decode=None):
        """One tool-free, metered call. A committed notice is fenced by its delivery attempt."""
        from ..web.screening import denies

        provider, started = self.fast_provider, self.clock()
        detail = {"actor": "fast_ds", "route": stage, "model": getattr(provider, "meter_model", None)
                  or getattr(provider, "model", None)}
        try:
            if provider is None:
                raise Rejected("fast_unconfigured")
            if denies(encode(context)):
                raise Rejected("policy_denied")
            rates = self.budget.rates
            if prices := getattr(provider, "fast_rates", None):
                limits = ("global_daily_calls", "global_daily_nano", "scope_daily_nano")
                rates = replace(prices, **{
                    k: min(filter(bool, (getattr(rates, k), getattr(prices, k))), default=0) for k in limits
                })
            budget = replace(self.budget, rates=rates, reserve=min(self.budget.reserve, max_tokens))
            payload, units = budget.fit(stage, instructions, egress.redact(context))
            response = replace(self, provider=provider, native_read=None, budget=budget)._invoke(
                run, "fast_" + stage, instructions, [{"role": "user", "content": payload}], (), units,
                timeout_s, deadline=started + int(timeout_s * 1000), fast=stage, guard=guard,
                effort=getattr(provider, "fast_effort", None), reply_reserve=self.budget.reserve - budget.reserve)
            text = getattr(response, "content", "")
            if (not isinstance(text, str) or not text.strip() or len(text) > 1024
                    or egress.SENSITIVE.search(egress.normalized(text)) or denies(text)):
                raise Rejected("invalid_output")
            value, decision = decode(text.strip()) if decode else (text.strip(), {"decision": "worded"})
            with self.store.write() as db:
                now = self.clock()
                (guard or check_lease)(db, run, now)
                trace(db, run["s"], run["id"], "fast_" + stage, "decision", now,
                      detail=dict(detail, ms=max(0, now-started), **decision))
            return value
        except Rejected as exc:
            if str(exc) in ("access_changed", "lease_lost"):
                raise
            code = str(exc)
        except (ValueError, TypeError, ArithmeticError):
            code = "invalid_output"
        if code != "model_unavailable":  # provider failures already have a sanitized call record
            with self.store.write() as db:
                now = self.clock()
                trace(db, run["s"], run["id"], "fast_" + stage, code, now, detail=dict(detail, ms=max(0, now-started)))
        return None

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
                deadline=None, effort=None, serial=False, fast=None, guard=None, reply_reserve=0):
        s, rid = run["s"], run["id"]
        price = self.budget.price_bound(instructions, messages, tools, units)
        hold = units + self.budget.reserve
        if isinstance(run,dict) and run.get("read"):
            deadline = min(deadline or read_deadline(run),read_deadline(run))
        with self.store.write() as db:
            now = self.clock()
            current = (guard or renew_step)(db, run, now)
            until = current["until_ms"] if deadline is None else min(current["until_ms"], deadline)
            if until <= now:
                raise Rejected("budget_exhausted")
            # The next call belongs to the main model and has its larger output reserve.
            review = stage == "review" and isinstance(run, dict) and run.get("read")
            if (review or fast in ("interrupt", "bind_media")) and not quota.can_review(
                    db, current, now, self.budget, units=units + reply_reserve):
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
        if fast:
            detail.update(actor="fast_ds", route=fast)
        started = self.clock()
        try:
            # Providers handle safe connection retries. A read timeout may already be billable.
            response = self.provider.chat(
                instructions=instructions, messages=messages, tools=tools,
                timeout_s=min(30, timeout_s, (until - now) / 1000),
                **({"max_output_tokens": self.budget.reserve} if fast else metering.output_limits(self.budget, self.provider)),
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
                (guard or check_lease)(db, run, self.clock())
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
