"""A signed, already installed Windows candidate can request an idle handoff."""
import json
import time
from unittest.mock import Mock

import pytest

from wechat_agent.config import AgentConfig
from wechat_agent.core.adapter_status import claims_paused, pause_claims, read_status
from wechat_agent.core.session import SessionRuntime
from wechat_agent.core.tools import ToolRegistry
from wechat_agent.storage.db import Database

OLD = "1a" * 8
NEW = "2b" * 8
REV = "3c" * 20


@pytest.fixture
def rt(tmp_path):
    cfg = AgentConfig(data_dir=tmp_path)
    db = Database(cfg.db_path)
    runtime = SessionRuntime(config=cfg, db=db, provider=Mock(), registry=ToolRegistry())
    state = tmp_path / "deploy_state"
    state.mkdir()
    (state / "release.json").write_text(json.dumps(dict(adapter=NEW, active=REV, phase="active")))
    (state / "deployed_sha").write_text(REV)
    assert runtime.poll_next_outbound(0, instance_id="sender") is None
    yield runtime
    db.close()


def beat(rt, **fields):
    raw = dict(adapterVersion=OLD, deliveryProtocol=2, wechatLogin="online", desktopState="available",
               listenerActive=True, instanceId="sender", pendingReceipts=0, updateState="staged", updateBuild=NEW)
    raw.update(fields)
    return rt.sync_heartbeat(startup=False, adapter=raw).get("adapterUpdate", {})


def held(rt, seconds=0):
    with rt.db.read() as c:
        return claims_paused(c, time.time() + seconds)


def send_fixture(rt, status="pending"):
    with rt.db.transaction() as c:
        c.execute("INSERT INTO outbound_commands(command_id,conversation_id,kind,status,created_at,updated_at)"
                  " VALUES('demo','a','text',?,?,?)", (status, time.time(), time.time()))


def test_no_release_without_verified_state_and_opt_in(rt):
    assert not rt.sync_heartbeat(startup=True, adapter={}).get("adapterUpdate")
    assert not beat(rt, updateState=None)
    assert not beat(rt, updateState="untrusted-device-name")
    with rt.db.read() as c:
        assert "untrusted" not in str(read_status(c))
    path = rt.config.data_dir / "deploy_state"
    (path / "deployed_sha").write_text("a" * 40)
    assert not beat(rt)
    for raw in ("{}", "[1]", "broken", '{"phase":"active","adapter":"not-a-build"}'):
        (path / "release.json").write_text(raw)
        assert not beat(rt)
    assert not held(rt)


@pytest.mark.parametrize("patch", [
    dict(wechatLogin="offline"), dict(listenerActive=False), dict(pendingReceipts=1),
    dict(desktopState="unknown"), dict(wechatWindow="blocked"), dict(receivingPaused=True), dict(instanceId="competitor"),
    dict(updateBuild="3c"*8), dict(deliveryProtocol=1), dict(deliveryProtocol=3), dict(updateState="invalid"),
    dict(adapterVersion=""), dict(updateState="rolled_back"), dict(instanceId=""),
])
def test_not_ready_does_not_pause_or_grant(rt, patch):
    assert beat(rt, **patch).get("action") != "switch"
    assert not held(rt)


@pytest.mark.parametrize("busy", ["inflight", "pending", "uncertain", "turn", "maintenance"])
def test_no_restart_during_active_work_or_existing_maintenance(rt, busy):
    if busy == "turn":
        with rt.db.transaction() as c:
            c.execute("INSERT INTO inbox_tasks(task_id,event_id,scope_id,payload_json,status,created_at,updated_at)"
                      " VALUES('a','a','a','{}','running',?,?)", (time.time(), time.time()))
    elif busy == "maintenance":
        pause_claims(rt.db, 200)
    else:
        send_fixture(rt, busy)
    assert beat(rt).get("action") != "switch"
    assert held(rt) == (busy == "maintenance")


def test_atomic_handoff_fences_both_senders_until_candidate_is_committed(rt):
    assert beat(rt, updateState="active", updateBuild="") == {"target": NEW, "action": "check"}
    assert beat(rt) == {"target": NEW, "action": "switch"}
    assert held(rt) and not held(rt, 201)
    assert beat(rt)["action"] == "switch"
    send_fixture(rt)
    assert rt.poll_next_outbound(0, instance_id="sender") is None
    assert beat(rt, adapterVersion=NEW, updateState="trial")["action"] != "confirm"
    candidate = dict(instanceId="replacement", adapterVersion=NEW, updateState="trial")
    assert beat(rt, **candidate, listenerActive=False)["action"] != "confirm"
    assert beat(rt, **candidate)["action"] == "confirm" and held(rt)
    assert beat(rt, **candidate)["action"] == "confirm"
    assert rt.poll_next_outbound(0, instance_id="replacement") is None
    assert beat(rt, instanceId="replacement", adapterVersion=NEW, updateState="active")["action"] == "active"
    assert not held(rt)
    assert rt.poll_next_outbound(0, instance_id="sender") is None
    assert rt.poll_next_outbound(0, instance_id="replacement")["id"] == "demo"


def test_rollback_releases_only_its_own_pause(rt):
    assert beat(rt)["action"] == "switch"
    pause_claims(rt.db, 240)
    assert beat(rt, updateState="rolled_back", instanceId="recovered")["action"] != "switch"
    assert held(rt, 215)


def test_reverted_sender_can_pick_up_new_work_immediately(rt):
    assert beat(rt)["action"] == "switch"
    send_fixture(rt)
    beat(rt, updateState="rolled_back", instanceId="recovered")
    assert not held(rt)
    assert rt.poll_next_outbound(0, instance_id="recovered")["id"] == "demo"


def test_uncertified_trial_cannot_claim_after_expiry(rt):
    beat(rt, updateState="trial", adapterVersion=NEW)
    send_fixture(rt)
    assert rt.poll_next_outbound(0, instance_id="sender") is None


@pytest.mark.parametrize("busy", [dict(updateState="waiting"), dict(pendingReceipts=1), {}, dict(updateState="invalid")])
def test_deferred_switch_releases_only_the_old_update_pause(rt, busy):
    assert beat(rt)["action"] == "switch"
    send_fixture(rt)
    assert beat(rt, updateDeferred=True, **busy)["action"] == "wait"
    assert not held(rt)
    assert rt.poll_next_outbound(0, instance_id="sender")["id"] == "demo"
    assert beat(rt).get("action") != "switch"


def test_stale_defer_cannot_clear_another_hold_or_interrupt_trial(rt):
    assert beat(rt)["action"] == "switch"
    beat(rt, updateDeferred=True, instanceId="other")
    beat(rt, updateDeferred=True, updateBuild="a"*16)
    assert held(rt)
    assert beat(rt, instanceId="trial", adapterVersion=NEW, updateState="trial")["action"] == "confirm"
    beat(rt, updateDeferred=True)
    assert held(rt)


def test_maintenance_not_released_by_deferred_switch(rt):
    assert beat(rt)["action"] == "switch"
    pause_claims(rt.db, 220)
    assert beat(rt, updateDeferred=True)["action"] == "wait"
    assert held(rt, 200)


def test_lost_response_does_not_reissue_switch_into_new_work(rt):
    assert beat(rt)["action"] == "switch"
    send_fixture(rt)
    assert beat(rt)["action"] == "wait"
    assert not held(rt)
    assert rt.poll_next_outbound(0, instance_id="sender")["id"] == "demo"


def test_lost_switch_never_overrides_a_new_maintenance_window(rt):
    assert beat(rt)["action"] == "switch"
    pause_claims(rt.db, 240)
    assert beat(rt)["action"] != "switch"
    assert held(rt, 200)


def test_retry_reporting_a_decline_does_not_start_a_new_handoff(rt):
    assert beat(rt)["action"] == "switch"
    for _ in range(2):
        assert beat(rt, updateDeferred=True)["action"] == "wait"
        assert not held(rt)
    assert beat(rt)["action"] == "switch"


def test_modal_during_handoff_releases_the_hold_before_a_trial(rt):
    assert beat(rt)["action"] == "switch" and held(rt)
    assert beat(rt, wechatWindow="blocked")["action"] == "wait" and not held(rt)
    assert beat(rt, wechatWindow="enabled")["action"] == "switch"
