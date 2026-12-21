from contextlib import closing

import pytest

from wechat_agent.v3.actions import Handler, Reply
from wechat_agent.v3.app import Application
from wechat_agent.v3.contracts import Message, Scope
from wechat_agent.v3.skills import Skill

from .support import ALICE, ROOM, Model, bind, visible


def run(app, model, scope, event, intent):
    bind(app, scope, ALICE, event, intent)
    rid = app.receive(scope, Message(event, ALICE, "问一下", app.clock(), True))
    assert app.work_one() == rid
    packet = app.delivery.claim(scope, "desk")
    assert packet and app.delivery.begin(scope, "desk", packet.attempt)
    app.delivery.receipt(scope, "desk", packet.attempt, "confirmed")
    return visible(app, scope), packet.text


def test_registered_skill_uses_one_gate_for_discovery_help_and_execution(tmp_path):
    calls, model = [], Model()
    def read(turn, request, args):
        calls.append((hasattr(turn, "grant"), hasattr(turn, "delivery"), hasattr(turn, "infer")))
        return Reply(text="已核验", derived=True)
    extra = Handler(Skill("proof", "查验", ("proofread",), "核对本群事例。"),
                    prepare=read, requires=("history.read",), group_only=True, examples=("核对事例",))
    cmd, help_request = {"action": "proofread"}, {"action": "help"}
    with closing(Application(tmp_path, provider=model, extra_handlers=(extra,), merge_ms=0)) as app:
        app.configure(ROOM, enabled=True)
        app.grant(ROOM, ALICE, set(), denied={"history.read"})
        allowed, text = run(app, model, ROOM, "a", help_request)
        assert "proofread" not in allowed and "核对事例" not in text
        assert run(app, model, ROOM, "b", cmd)[1] != "已核验"
        app.grant(ROOM, ALICE, set(), denied=set())
        allowed, text = run(app, model, ROOM, "c", help_request)
        assert "proofread" in allowed and "核对事例" in text
        assert run(app, model, ROOM, "d", cmd)[1] == "已核验"
        app.set_skill(ROOM, "proof", enabled=False)
        allowed, text = run(app, model, ROOM, "e", help_request)
        assert "proofread" not in allowed and "核对事例" not in text
        assert run(app, model, ROOM, "f", cmd)[1] != "已核验"
        dm = Scope("account", "dm", "alice")
        app.configure(dm, enabled=True)
        app.grant(dm, ALICE, {"history.read"})
        assert run(app, model, dm, "dm", cmd)[1] != "已核验"
    assert calls == [(False, False, True)]


def test_duplicate_handlers_fail_before_creating_a_database(tmp_path):
    extra = Handler(Skill("second", "冲突", ("answer",), ""), prepare=lambda *_: None)
    with pytest.raises(ValueError, match="ambiguous_catalog"):
        Application(tmp_path, provider=Model(), extra_handlers=(extra,))
    assert not (tmp_path / "v3.sqlite3").exists()
