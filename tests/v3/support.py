from datetime import timedelta
import json
from types import SimpleNamespace

from evals.v3.scenarios import FRIDAY
from wechat_agent.v3.app import Application, Message, Scope
from wechat_agent.v3.calendar import stamp

ROOM = Scope("account", "group", "a")
ALICE = "alice"
MONTH = {"action": "create", "trigger": {"kind": "monthly", "day": 4}, "text": "发月报"}
WEEK = {"action": "create", "trigger": {"kind": "weekly", "weekday": 5, "hour": 21},
        "period": "this_week", "format": "image"}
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
        return SimpleNamespace(content=json.dumps(reply, ensure_ascii=False), input_tokens=10, output_tokens=4)


def build(tmp_path):
    model = Model()
    time = [stamp(FRIDAY - timedelta(hours=1))]
    apps = []

    def open_app():
        a = Application(tmp_path, provider=model, merge_ms=0, clock=lambda: time[0])
        apps.append(a)
        return a

    app = open_app()
    app.configure(ROOM, enabled=True)
    app.grant(ROOM, ALICE, {"schedule.repeat", "schedule.report", "history.read"})
    return SimpleNamespace(app=app, model=model, now=time, reopen=open_app, apps=apps)


def ask(rig, key, text, decision, actor=ALICE):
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
