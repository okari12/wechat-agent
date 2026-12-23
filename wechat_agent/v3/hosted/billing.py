"""One prepaid tool attempt per task, even after revision, timeout, cancellation or process loss."""

from __future__ import annotations

from dataclasses import replace

import httpx

from ..contracts import Rejected, digest, encode
from ..persistence.runtime import check_lease, read_deadline, renew_step
from ..persistence.storage import trace
from ..policy import metering, quota
from ..scheduling.calendar import window

STAGE = "hosted_search"


def _suspended(db, profile):
    port = profile.hosted
    # A schema upgrade invalidates queued requests, but it cannot clear a prior meter breach.
    old = digest(
        "read-v2",
        profile.protocol,
        profile.model,
        profile.endpoint,
        profile.image_in,
        profile.effort,
        profile.actions,
        profile.chat_continuation,
    )
    legacy = digest("hosted-verified", old, port.verification_id)
    return db.execute(
        "SELECT 1 FROM hosted_suspensions WHERE verification IN (?,?)", (port.attestation, legacy)
    ).fetchone()


def _headroom(db, turn, run, plan, current, now, *, selecting):
    """At discovery include the next model exchange. At dispatch it has already been charged."""
    profile, budget = turn.native_read, turn.budget
    port = profile.hosted
    if (
        not port
        or budget.rates != port.rates
        or not port.matches(profile)
        or run["read"]["connection"] != profile.key
    ):
        raise Rejected("hosted_unverified")
    if _suspended(db, profile):
        raise Rejected("hosted_suspended")
    body = plan.body()
    reserve = body["max_output_tokens"]
    charge = port.max_input_tokens
    floor = budget.estimate("", '{"messages":[],"tools":[]}')
    estimate = budget.estimate("", encode(body))
    remaining = 2 + int(selecting)
    if (
        type(floor) is not int
        or floor <= 0
        or type(estimate) is not int
        or not 0 < estimate <= charge
        or budget.reserve < reserve
        or charge + reserve > budget.window
        or quota.remaining(db, run["s"], now, budget, current["model_calls"]) < remaining + 1
        or quota.headroom(db, run, budget) < charge + reserve + remaining * (floor + budget.reserve)
    ):
        raise Rejected("turn_budget")
    rates = budget.rates
    keep = remaining * (floor * rates.input_nano + budget.reserve * rates.output_nano)
    return body, keep


def preflight(db, turn, run, plan):
    """Check affordability before advertising the tool. No ticket or network I/O here."""
    if db.execute(
        "SELECT 1 FROM model_usage WHERE s=? AND run=? AND stage=?", (run["s"], run["id"], STAGE)
    ).fetchone():
        # A settled or uncertain attempt must still reach recovery and evidence handling.
        return
    now = turn.clock()
    current = check_lease(db, run, now)
    _, keep = _headroom(db, turn, run, plan, current, now, selecting=True)
    check_cost(db, turn, run, now, turn.native_read.hosted.capability.max_cost_nano + keep)


def check_cost(db, turn, run, now, required):
    rates = turn.budget.rates
    if not (rates.scope_daily_nano or rates.global_daily_nano):
        return
    total, group = metering.daily_cost(db, run["s"], window("today", now)[0])
    if (rates.scope_daily_nano and group + required > rates.scope_daily_nano) or (
        rates.global_daily_nano and total + required > rates.global_daily_nano
    ):
        raise Rejected("turn_budget")


def authorize(turn, run, actions, plan, timeout):
    port = turn.native_read.hosted
    budget = turn.budget
    with turn.store.write() as db:
        now = turn.clock()
        current = renew_step(db, run, now)
        for capability in ("hosted_search", "search", "web_fetch"):
            actions.require(db, run, capability)
        s, rid = run["s"], run["id"]
        if db.execute(
            "SELECT 1 FROM model_usage WHERE s=? AND run=? AND stage=?", (s, rid, STAGE)
        ).fetchone():
            raise Rejected("result_unknown")
        body, keep = _headroom(db, turn, run, plan, current, now, selecting=False)
        left = (min(current["until_ms"], read_deadline(run)) - now) / 1000
        if left < 9:
            raise Rejected("budget_exhausted")
        ticket = turn.reserve(
            db,
            current,
            STAGE,
            now,
            port.max_input_tokens,
            budget=replace(budget, reserve=body["max_output_tokens"]),
            provider=port,
            fixed_nano=port.fee_nano,
            headroom=keep,
        )
    return ticket, body, min(timeout, left - 6)


def _breach(db, run, ticket, port, response, limit):
    """Unverified results are never evidence. An observed overrun still increases the hold."""
    incoming = getattr(response, "input_tokens", None)
    outgoing = getattr(response, "output_tokens", None)
    operations = getattr(response, "hosted_calls", ())
    count = len(operations) if isinstance(operations, (list, tuple)) else 0
    incoming = incoming if type(incoming) is int and incoming > 0 else 0
    outgoing = outgoing if type(outgoing) is int and outgoing > 0 else 0
    if incoming <= port.max_input_tokens and outgoing <= limit and count <= 1:
        return False
    # The cache discount is unverified. Reserve the full rate and cap malformed counters
    # at the accounting limits. No hold is released without reconciliation.
    inputs, outputs = min(incoming, 100_000_000), min(outgoing, 100_000_000)
    charge = (
        (inputs or port.max_input_tokens) * port.rates.input_nano
        + (outputs or limit) * port.rates.output_nano
        + max(1, min(count, 1_000)) * port.fee_nano
    )
    db.execute(
        "UPDATE model_usage SET reserved=max(reserved,?),inputs=?,outputs=? WHERE ticket=?",
        (charge, inputs, outputs, ticket),
    )
    extra = max(0, inputs - port.max_input_tokens) + max(0, outputs - limit)
    db.execute(
        "UPDATE run_budget SET reserved=reserved+? WHERE s=? AND run=?",
        (extra, run["s"], run["id"]),
    )
    db.execute("INSERT OR IGNORE INTO hosted_suspensions VALUES(?,?)", (port.attestation, ticket))
    return True


def recover(turn, run, stage=STAGE):
    """Recovery has no response. Do not release the cost hold or emit a second request."""
    with turn.store.write() as db:
        check_lease(db, run, turn.clock())
        db.execute(
            "UPDATE model_usage SET state='uncertain' WHERE s=? AND run=? AND stage=? AND state='pending'",
            (run["s"], run["id"], stage),
        )


def perform(turn, run, actions, plan, timeout):
    try:
        ticket, body, timeout = authorize(turn, run, actions, plan, timeout)
    except Rejected as exc:
        if str(exc) in ("cost_limit", "daily_limit", "turn_budget", "model_limit", "budget_exhausted"):
            return "budget_exhausted", ()
        if str(exc) in ("result_unknown", "hosted_unverified", "hosted_suspended"):
            return str(exc), ()
        raise
    port = turn.native_read.hosted
    response = None
    limit = body["max_output_tokens"]
    started = turn.clock()
    # There is exactly one transport boundary. The adapter cannot see a Turn, session, or other messages.
    try:
        response = port.send_once(body, timeout)
        code, urls = plan.inspect(response)
        if response.input_tokens > port.max_input_tokens:
            code, urls = "result_unknown", ()
    except (OSError, httpx.HTTPError, RuntimeError, AttributeError, TypeError, ValueError, KeyError):
        # Nothing in a transport exception proves the upstream did not already perform the search.
        code, urls = "result_unknown", ()
    finished = turn.clock()
    with turn.store.write() as db:
        if _breach(db, run, ticket, port, response, limit):
            code, urls = "hosted_meter_anomaly", ()
        if code in ("result_unknown", "hosted_meter_anomaly"):
            db.execute(
                "UPDATE model_usage SET state='uncertain' WHERE ticket=? AND state='pending'", (ticket,)
            )
            tokens = (0, 0)
        else:
            tokens = metering.finish(db, ticket, port.rates, response, fixed_nano=port.fee_nano,
                                     token_hold=port.max_input_tokens + limit)
        trace(db, run["s"], run["id"], STAGE, code, finished, tokens_in=tokens[0], tokens_out=tokens[1],
              detail={"provider": "hosted", "model": body.get("model"), "ms": max(0, finished - started)})
    # Settlement is durable regardless of lease loss or revocation while the provider was running.
    with turn.store.read() as db:
        check_lease(db, run, turn.clock())
    return code, urls
