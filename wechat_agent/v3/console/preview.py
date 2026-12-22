"""One submitted sample, one isolated application, no route to a real outbox."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from ..app import Application
from ..context import conversation
from ..contracts import Message, Rejected, Scope, digest
from ..hosted.providers import failure_code
from ..policy import features, metering, quota
from . import management
from .panel import Stale

_ALLOWED = ("dialogue", "memory", "grounded_memory", "schedules", "fortune")


def run(panel, args, token, audience):
    if (set(args) != {"scope", "request_id", "revision", "text"} or not isinstance(args["scope"], str)
            or not isinstance(args["text"], str) or not 1 <= len(args["text"].strip()) <= len(args["text"]) <= 2000
            or "\x00" in args["text"]):
        raise Rejected("invalid_request")
    app, s = panel.app, args["scope"]

    def authorize(db):
        operator = panel.sessions.authority(db, token, audience)
        operator.require(s, "simulate")
        row = management.get_scope(db, operator, s)
        if not row["enabled"]:
            raise Rejected("unavailable")
        revision = management.revision(db, row)
        if revision != args["revision"]:
            raise Stale(revision)
        return operator, row

    with app.store.write() as db:
        operator, row = authorize(db)
        if not db.execute(
            "INSERT OR IGNORE INTO console_operations VALUES(?,?,?,?,?,?,?)",
            (operator.device, digest(args["request_id"]), s, "simulate", digest("preview", args),
             args["revision"], app.clock()),
        ).rowcount:
            raise Rejected("preview_used")
        limits = quota.limits(db, s, app.budget)
        role = conversation.persona(db, s) if operator.permits(s, "persona") else None
        enabled = {k for k in _ALLOWED if features.allowed(db, s, k)}
        scope = Scope("preview", row["kind"], "sample")

    if "memory" in enabled and app.native_read and app.native_read.actions:
        enabled.add("grounded_memory")
    denied = None

    def chat(**kw):
        nonlocal denied
        try:
            with app.store.write() as db:
                authorize(db)
                now = app.clock()
                quota.reserve_call(db, s, now, limits)
                units = app.budget.exchange(kw["instructions"], kw["messages"], kw["tools"])
                units = app.budget.price_bound(kw["instructions"], kw["messages"], kw["tools"], units)
                ticket = metering.reserve(db, s, digest("preview", args["request_id"]), "preview",
                                          now, app.budget, units, app.provider)
        except Rejected as exc:
            denied = exc
            raise
        try:
            response = app.provider.chat(**kw, **metering.output_limits(app.budget, app.provider))
        except Exception as exc:
            with app.store.write() as db:
                metering.fail(db, ticket, exc, failure_code(exc))
            raise
        with app.store.write() as db:
            metering.finish(db, ticket, app.budget.rates, response)
        return response

    with (
        TemporaryDirectory(prefix="console-sample-") as root,
        closing(
            Application(
                Path(root),
                clock=app.clock,
                budget=replace(app.budget, rates=metering.Rates()),
                provider=SimpleNamespace(chat=chat),
                merge_ms=0,
                native_read=replace(app.native_read, hosted=None, hosted_image=None)
                if app.native_read
                else None,
            )
        ) as sample,
    ):
        sample.configure(scope, enabled=True)
        sample.grant(scope, "guest", {"schedule.repeat"})
        if role:
            sample.set_persona(scope, **role)
        with sample.store.write() as db:
            # The live provider wrapper owns the daily allowance shared with real conversations.
            quota.configure(db, scope.key, sample.budget, **dict(limits, daily_calls=0))
            for skill in sample.runner.actions.handlers:
                features.configure(db, scope.key, sample.runner.actions.handlers, skill, skill in enabled)
        rid = sample.receive(scope, Message("sample", "guest", args["text"], app.clock(), addressed=True))
        if not rid or sample.work_one() != rid:
            raise Rejected("preview_unavailable")
        if denied:
            raise denied
        packet = sample.delivery.claim(scope, "simulator")
        if not packet or packet.kind != "text" or not sample.delivery.begin(scope, "simulator", packet.attempt):
            raise Rejected("preview_unavailable")
        sample.delivery.receipt(scope, "simulator", packet.attempt, "confirmed")
        status = sample.status(scope, "guest", rid)
    with app.store.read() as db:
        authorize(db)
    return {"text": packet.text, "calls": status["model_calls"], "reason": status["reason"]}
