import json
from datetime import timedelta
from types import SimpleNamespace

from evals.v3.replay import ServiceRunner, bind
from evals.v3.scenarios import FRIDAY
from wechat_agent.types import LLMResponse
from wechat_agent.v3.app import Application, Message, Scope
from wechat_agent.v3.hosted.providers import NativeRead
from wechat_agent.v3.scheduling.calendar import stamp

ROOM = Scope("account", "group", "a")
ALICE = "alice"
# Deliberately synthetic identifiers for redaction tests. Never use deployment samples.
SYNTHETIC_MEMBER = f"wxid_synthetic{1:03d}"
SYNTHETIC_KEY = "sk-" + "n" * 32
MONTH = {"action": "create", "trigger": {"kind": "monthly", "day": 4}, "text": "发月报"}
ANALYSIS = {"topics": [{"title": "校对", "body": "本周已确认", "refs": [1]}], "quotes": [1]}


class Model:
    def __init__(self):
        self.replies = []
        self.calls = []

    def chat(self, **kw):
        self.calls.append(kw)
        assert self.replies, "unexpected model request"
        reply = self.replies.pop(0)
        if callable(reply):
            reply = reply()
        if isinstance(reply, LLMResponse):
            return reply
        return SimpleNamespace(
            content=reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False),
            input_tokens=10,
            output_tokens=4,
        )


def build(tmp_path):
    model = Model()
    time = [stamp(FRIDAY - timedelta(hours=1))]
    apps = []

    def open_app():
        a = Application(tmp_path, provider=model, merge_ms=0, clock=lambda: time[0])
        if apps and isinstance(apps[-1].runner, ServiceRunner):
            a.runner = ServiceRunner(**vars(a.runner), orders=apps[-1].runner.orders)
        apps.append(a)
        return a

    app = open_app()
    app.configure(ROOM, enabled=True)
    app.grant(ROOM, ALICE, {"schedule.repeat", "schedule.report", "history.read"})
    return SimpleNamespace(app=app, model=model, now=time, reopen=open_app, apps=apps)


def enable_tools(rig, **options):
    rig.app.native_read = NativeRead("responses", "sample", actions=True, **options)


def ask(rig, key, text, decision, actor=ALICE):
    if isinstance(decision, dict) and decision.get("action") not in (None, "answer"):
        bind(rig.app, ROOM, actor, key, decision)
    else:
        rig.model.replies.append(decision)
    request = rig.app.receive(ROOM, Message(key, actor, text, rig.now[0], addressed=True))
    assert rig.app.work_one() == request
    return request


def deliver(rig, status="confirmed", device="desk", *, scope=ROOM):
    delivery = rig.app.delivery
    row = delivery.claim(scope, device)
    assert row is not None
    assert delivery.begin(scope, device, row.attempt)
    delivery.receipt(scope, device, row.attempt, status)
    return row


def failed_delivery(rig, *codes, scope=ROOM):
    """Check the actual failure behind this packet, without pinning the public fallback wording."""
    packet = deliver(rig, scope=scope)
    with rig.app.store.read() as db:
        reason = db.execute(
            "SELECT r.reason FROM outbox o JOIN runs r ON r.s=o.s AND r.id=o.run WHERE o.s=? AND o.id=?",
            (scope.key, packet.item),
        ).fetchone()[0]
    assert reason in codes, (reason, codes)
    assert packet.kind == "text" and 0 < len(packet.text) <= 60
    assert reason not in packet.text and not packet.asset
    return packet
