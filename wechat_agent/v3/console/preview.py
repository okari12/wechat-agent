"""One submitted sample, one isolated application, no route to a real outbox."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from .. import conversation, features, management, quota
from ..app import Application
from ..contracts import Message, Rejected, Scope, digest
from .panel import Stale

_ALLOWED = ("dialogue", "memory", "schedules", "fortune")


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

    denied = None

    def chat(**kw):
        nonlocal denied
        try:
            with app.store.write() as db:
                authorize(db)
                quota.reserve_call(db, s, app.clock(), limits)
        except Rejected as exc:
            denied = exc
            raise
        return app.provider.chat(**kw)

    with TemporaryDirectory(prefix="console-sample-") as root, closing(Application(
            Path(root), clock=app.clock, budget=app.budget, provider=SimpleNamespace(chat=chat), merge_ms=0)) as sample:
        sample.configure(scope, enabled=True)
        sample.grant(scope, "guest", {"schedule.repeat"})
        if role:
            sample.set_persona(scope, **role)
        with sample.store.write() as db:
            # The live provider wrapper owns the daily allowance shared with real conversations.
            quota.configure(db, scope.key, sample.budget, **dict(limits, daily_calls=0))
            for skill in sample.runner.kernel.skills:
                features.configure(db, scope.key, sample.runner.kernel.skills, skill, skill in enabled)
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
