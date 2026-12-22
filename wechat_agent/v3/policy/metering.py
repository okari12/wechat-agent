"""Per-model, operator-supplied rates. All amounts in SQLite are integer nanoyuan."""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal

import httpx

from ..contracts import Rejected, identifier
from ..scheduling.calendar import window

YUAN = 1_000_000_000


@dataclass(frozen=True)
class Rates:
    model: str = ""
    input_nano: int = 0
    cached_nano: int = 0
    output_nano: int = 0
    scope_daily_nano: int = 0
    global_daily_nano: int = 0
    global_daily_calls: int = 0

    def __post_init__(self):
        for values, limit in (
            ((self.input_nano, self.cached_nano, self.output_nano), 10**7),
            ((self.scope_daily_nano, self.global_daily_nano), 10**16),
            ((self.global_daily_calls,), 10**7),
        ):
            if any(type(v) is not int or not 0 <= v <= limit for v in values):
                raise ValueError("invalid_rates")
        if self.model:
            identifier(self.model)
            if not self.input_nano or not self.output_nano or self.cached_nano > self.input_nano:
                raise ValueError("invalid_rates")
        elif self.input_nano or self.output_nano or self.cached_nano or self.scope_daily_nano or self.global_daily_nano:
            raise ValueError("unpriced_model")


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate_rates")
    return obj


def _units(value, scale):
    if type(value) not in (int, Decimal) or not 0 <= value <= 10**7:
        raise ValueError("invalid_rate")
    if not value:
        return 0
    if value < Decimal("0.000000001"):
        raise ValueError("invalid_precision")
    num, den = value.as_integer_ratio()
    if num * scale % den:
        raise ValueError("invalid_precision")
    return num * scale // den


def load(path, model):
    if path is None:
        return Rates()
    with path.open("rb") as f:
        raw = f.read(4097)
    if len(raw) > 4096:
        raise ValueError("invalid_rates")
    data = json.loads(raw.decode("utf-8"), parse_float=Decimal, object_pairs_hook=_unique)
    if (
        not isinstance(data, dict)
        or not data
        or set(data)
        - {
            "model",
            "input_per_million",
            "output_per_million",
            "cached_per_million",
            "scope_daily_yuan",
            "global_daily_yuan",
            "global_daily_calls",
        }
    ):
        raise ValueError("invalid_rates")
    target = data.get("model", "")
    if target != model and set(data) != {"global_daily_calls"}:
        raise ValueError("unpriced_model")
    base = data.get("input_per_million", 0)
    return Rates(
        target,
        _units(base, 1000),
        _units(data.get("cached_per_million", base), 1000),
        _units(data.get("output_per_million", 0), 1000),
        _units(data.get("scope_daily_yuan", 0), YUAN),
        _units(data.get("global_daily_yuan", 0), YUAN),
        data.get("global_daily_calls", 0),
    )


def output_limits(budget, provider):
    # An endpoint accepting a field is not proof it enforces it. Require an operator-verified
    # connection whenever the operator advertises a monetary ceiling.
    if getattr(provider, "verified_output_limit", False) is True:
        return {"max_output_tokens": budget.reserve}
    if budget.rates.global_daily_nano or budget.rates.scope_daily_nano:
        raise Rejected("unverified_limit")
    return {}


def daily_cost(db, scope, day):
    """Count unsettled requests and bounded estimates in both daily ceilings."""
    return db.execute(
        "SELECT coalesce(sum(cost),0),coalesce(sum(cost) FILTER (WHERE s=?),0) FROM "
        "(SELECT s,CASE WHEN state IN ('pending','uncertain','bounded') THEN reserved ELSE nano END AS cost "
        "FROM model_usage WHERE day=?)",
        (scope, day),
    ).fetchone()


def reserve(db, s, run, stage, now, budget, units, provider, *, fixed_nano=0, headroom=0):
    """Caller owns the quota transaction. This call is already in daily_usage."""
    rates = budget.rates
    day = window("today", now)[0]
    if rates.model and rates.model != getattr(provider, "meter_model", None):
        raise Rejected("unpriced_model")
    output_limits(budget, provider)
    if rates.global_daily_calls:
        calls = db.execute("SELECT coalesce(sum(calls),0) FROM daily_usage WHERE day=?", (day,)).fetchone()[0]
        if calls > rates.global_daily_calls:
            raise Rejected("daily_limit")
    estimate = units * rates.input_nano + budget.reserve * rates.output_nano + fixed_nano
    if rates.global_daily_nano or rates.scope_daily_nano:
        total, group = daily_cost(db, s, day)
        if (rates.scope_daily_nano and group + estimate + headroom > rates.scope_daily_nano) or (
            rates.global_daily_nano and total + estimate + headroom > rates.global_daily_nano
        ):
            raise Rejected("cost_limit")
    return db.execute(
        "INSERT INTO model_usage(s,run,stage,day,started,state,reserved) VALUES(?,?,?,?,?,'pending',?)",
        (s, run, stage, day, now, estimate),
    ).lastrowid


def _release(db, ticket, hold, actual):
    if hold:
        db.execute(
            "UPDATE run_budget SET reserved=reserved-?+? WHERE (s,run)="
            "(SELECT s,run FROM model_usage WHERE ticket=?)",
            (hold, actual, ticket),
        )


def fail(db, ticket, exc, code, *, token_hold=0):
    refused = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)) or code in (
        "model_auth",
        "model_rate_limit",
        "model_rejected",
    )
    changed = db.execute(
        "UPDATE model_usage SET state=? WHERE ticket=? AND state='pending'",
        ("rejected" if refused else "uncertain", ticket),
    )
    if refused and changed.rowcount:
        _release(db, ticket, token_hold, 0)


def finish(db, ticket, rates, response, *, fixed_nano=0, token_hold=0):
    original = (
        getattr(response, "input_tokens", None),
        getattr(response, "output_tokens", None),
        getattr(response, "cached_input_tokens", 0),
    )

    def valid(n):
        return type(n) is int and 0 <= n <= 100_000_000

    inputs, outputs, cached = (n if valid(n) else 0 for n in original)
    model = getattr(response, "raw_model", "")
    reported = getattr(response, "usage_reported", None)
    amount = 0
    if (
        not all(map(valid, original))
        or cached > inputs
        or reported is False
        or (reported is None and not (inputs or outputs))
        or (rates.model and model and model != rates.model)
    ):
        state = "uncertain"
    elif rates.model:
        state = "settled"
        amount = ((inputs - cached) * rates.input_nano + cached * rates.cached_nano
                  + outputs * rates.output_nano + fixed_nano)
    else:
        state = "unpriced"
    changed = db.execute(
        "UPDATE model_usage SET state=?,inputs=?,cached=?,outputs=?,nano=? WHERE ticket=? AND state='pending'",
        (state, inputs, cached if cached <= inputs else 0, outputs, amount, ticket),
    )
    if changed.rowcount and state != "uncertain":
        _release(db, ticket, token_hold, inputs + outputs)
    return inputs, outputs


def summary(db, s, now, *, run=None):
    by, scope = ("run", run) if run is not None else ("day", window("today", now)[0])
    row = db.execute(
        "SELECT count(*) calls,coalesce(sum(inputs),0) input,coalesce(sum(outputs),0) output,"
        "coalesce(sum(cached),0) cached,coalesce(sum(nano),0) nano,"
        "coalesce(sum(reserved) FILTER (WHERE state IN ('pending','uncertain','bounded')),0) held,"
        "count(*) FILTER (WHERE state='settled') settled,count(*) FILTER (WHERE state='unpriced') unpriced,"
        "count(*) FILTER (WHERE state='rejected') rejected,"
        "count(*) FILTER (WHERE state IN ('pending','uncertain')) uncertain "
        f"FROM model_usage WHERE s=? AND {by}=?",
        (s, scope),
    ).fetchone()
    return dict(row)
