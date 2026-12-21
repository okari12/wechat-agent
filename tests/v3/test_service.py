"""A local adapter exercises real HTTP boundaries using only synthetic events."""
import base64
import hashlib
from pathlib import Path
from threading import Event

import pytest

from evals.v3.scenarios import MONDAY, MONTHLY
from wechat_agent.v3.app import Message
from wechat_agent.v3.delivery.gateway import LocalGateway
from wechat_agent.v3.reporting.render import FONTS
from wechat_agent.v3.scheduling.calendar import stamp
from wechat_agent.v3.service import workers

from .http_support import event, running_gateway
from .support import ALICE, MONTH, ROOM, ask, bind, deliver


def test_large_events_always_receive_a_reason_even_on_windows(rig):
    with running_gateway(rig.app) as client:
        for size in (263000, 300000, 410000, 520000) * 4:
            response = client.post("events", json=dict(event(rig), text="x" * size))
            assert response.status_code == 413 and response.json() == {"error": "too_large"}
        assert client.post("events", json=event(rig)).status_code == 200


def test_requires_binding_and_well_formed_json(rig, capsys):
    with pytest.raises(ValueError):
        LocalGateway(rig.app, ROOM, "desk", "short", port=0)
    with running_gateway(rig.app) as client:
        for path in ("events", "history", "outbox/claim", "outbox/begin", "outbox/receipt", "runs/status"):
            assert client.post(path, headers={"Authorization": "wrong"}, json=event(rig)).status_code == 401
        assert client.post("events", json=dict(event(rig), peer="other")).status_code == 400
        assert client.post("events", json=dict(event(rig), at=True)).status_code == 400
        assert client.post("events", json=dict(event(rig), addressed=1)).status_code == 400
        assert client.post("events", json=dict(event(rig), text="x"*300000)).status_code == 413
        assert client.post("events", content='{}').status_code == 415
        assert client.post("events", content='{"key":"1","key":"2"}',
                           headers={"Content-Type": "application/json"}).status_code == 400
        assert client.post("outbox/claim", json={"ready": 1}).status_code == 400
        assert client.post("outbox/claim", json={"device": "other", "ready": True}).status_code == 400
        assert client.post("configuration", json={}).status_code == 404
        assert client.post("history", json={"events": [event(rig), {}]}).status_code == 400
        with rig.app.store.read() as db:
            assert not db.execute("SELECT 1 FROM events").fetchone()
    captured = capsys.readouterr()
    assert MONTHLY not in captured.err + captured.out


def test_flow_receipt_and_scoped_trace(rig):
    bind(rig.app, ROOM, ALICE, "msg", MONTH)
    with running_gateway(rig.app) as client:
        def post(path, body):
            result = client.post(path, json=body)
            assert result.status_code == 200, result.text
            assert result.headers["cache-control"] == "no-store"
            return result.json()

        req = event(rig)
        run = post("events", req)["run"]
        assert post("events", req)["run"] == run
        assert client.post("events", json=dict(req, text="冲突")).status_code == 409
        assert rig.app.work_one() == run
        assert post("outbox/claim", {"ready": False})["packet"] is None
        pkt = post("outbox/claim", {"ready": True})["packet"]
        assert "asset" not in pkt and "2027-01-04" in pkt["text"] and pkt["number"] == 1
        args = {"attempt": pkt["attempt"]}
        assert post("outbox/begin", args)["permit"]
        assert not post("outbox/begin", args)["permit"]
        for _ in range(2):
            assert post("outbox/receipt", dict(args, result="confirmed"))["state"] == "confirmed"
        info = post("runs/status", {"run": run, "actor": ALICE})
        assert info["delivery"] == ["confirmed"] and info["state"] == "committed"
        assert info["model_calls"] == 0 and info["trace"][-1]["code"] == "confirmed"
        assert ALICE not in str(info) and "发月报" not in str(info)
        assert client.post("runs/status", json={"run": run, "actor": "other"}).status_code == 404
        assert post("outbox/claim", {"ready": True})["packet"] is None


@pytest.mark.parametrize("corrupt", [False, True])
def test_history_never_runs_and_image_transfers_without_filesystem_path(rig, corrupt):
    pytest.importorskip("PIL.Image")
    if not any(Path(p).is_file() for p in FONTS):
        pytest.skip("CJK font required")
    with running_gateway(rig.app) as client:
        past = dict(event(rig), text="上周校对", key="old", addressed=False, at=stamp(MONDAY))
        assert client.post("history", json={"events": [past, event(rig)]}).status_code == 200
        assert rig.app.work_one() is None
        bind(rig.app, ROOM, ALICE, "ask", {"action": "report", "period": "previous_week", "format": "image"})
        rig.model.replies.extend([{}])
        req = client.post("events", json=dict(event(rig), text="总结上周", key="ask"))
        assert req.json()["run"] == rig.app.work_one()
        if corrupt:
            target, = rig.app.store.root.glob("v3-report-*.png")
            target.write_bytes(b"damaged")
        pkt = client.post("outbox/claim", json={"ready": True}).json()["packet"]
        assert "asset" not in pkt and str(rig.app.store.root) not in str(pkt)
        if corrupt:
            assert pkt["kind"] == "text" and "1 条消息" in pkt["text"]
            assert "image" not in pkt
        else:
            data = base64.b64decode(pkt["image"], validate=True)
            assert data.startswith(b"\x89PNG") and hashlib.sha256(data).hexdigest() == pkt["sha256"]


def test_timer_can_fire_during_slow_model_and_stops_on_exit(rig):
    ask(rig, "m", MONTHLY, MONTH)
    deliver(rig)
    rig.now[0] = rig.app.jobs(ROOM, ALICE)[0].next_at - 100
    start, released, ticked = Event(), Event(), Event()
    original = rig.app.register_due

    def slow():
        start.set()
        assert released.wait(4)
        return {"action": "list"}

    def tick():
        count = original()
        if count:
            ticked.set()
        return count

    rig.app.register_due = tick
    rig.model.replies.append(slow)
    run = rig.app.receive(ROOM, Message("r", ALICE, "查日程", rig.now[0], True))
    with workers(rig.app, ROOM, interval=0.02):
        try:
            assert start.wait(2)
            rig.now[0] += 100
            assert ticked.wait(2)
            assert "定时提醒" in deliver(rig).text
            assert rig.app.cancel(ROOM, ALICE, run)
        finally:
            released.set()
    assert rig.app.delivery.claim(ROOM, "desk") is None
    assert rig.app.status(ROOM, ALICE, run)["state"] == "cancelled"
