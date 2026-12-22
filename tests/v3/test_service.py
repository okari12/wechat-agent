"""A local adapter exercises real HTTP boundaries using only synthetic events."""
import pytest

from evals.v3.scenarios import MONTHLY
from wechat_agent.v3.delivery.gateway import LocalGateway

from .http_support import event, running_gateway
from .support import ROOM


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
