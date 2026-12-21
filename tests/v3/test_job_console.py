"""Chat-only agent creation, shared scheduling controls and redacted execution facts."""

import pytest

from wechat_agent.v3.activity import projection
from wechat_agent.v3.contracts import Message, Rejected
from wechat_agent.v3.delivery.outbox import enqueue
from wechat_agent.v3.hosted.providers import NativeRead
from wechat_agent.v3.scheduling import job_tasks, jobs

from .support import ALICE, MONTH, ROOM, deliver
from .test_operator_commands import panel  # noqa: F401
from .test_operator_jobs import PATH, post
from .test_operator_records import scoped

PROFILE = NativeRead("responses", "sample", actions=True)
TASK = {
    "objective": "归纳本群的保密议题",
    "connection": PROFILE.key,
}
CREATE = {"action": "create", "trigger": MONTH["trigger"], "task": TASK}


@pytest.fixture
def delegated(panel):  # noqa: F811
    r = panel
    r.app.native_read = PROFILE
    r.app.grant(ROOM, ALICE, {"schedule.agent", "schedule.repeat", "history.read"})
    now = r.now[0]
    r.creation = r.app.receive(
        ROOM, Message("order", ALICE, TASK["objective"], now, addressed=True)
    )
    with r.app.store.write() as db:
        receipt = jobs.change(db, ROOM.key, ALICE, CREATE, now, receipt_for=r.creation)
        db.execute(
            "UPDATE runs SET state='committed',reason='create' WHERE s=? AND id=?",
            (ROOM.key, r.creation),
        )
        enqueue(db, ROOM.key, r.creation, now, receipt)
    deliver(r)
    return r


def plan(client):
    (item,) = client.request("GET", PATH)["data"]["items"]
    assert item["format"] == "agent" and not item["period"] and not item["focus"]
    assert (
        not {"text", "task", "objective", "connection"} & item.keys()
    )
    return item


def test_only_timing_and_state_can_change_on_mac_and_phone(delegated):
    r = delegated
    for client in (r.mac, r.phone, scoped(r, "schedule")):
        with pytest.raises(Rejected, match="invalid_arguments"):
            post(client, CREATE, key="inject")
        with pytest.raises(Rejected):
            post(
                client,
                {
                    "action": "edit",
                    "ref": plan(client)["ref"],
                    "changes": {"text": "普通提醒"},
                },
                key="rewrite",
            )
    initial = plan(r.phone)
    post(
        r.mac,
        {"action": "edit", "ref": initial["ref"], "changes": {"hour": 10}},
        key="edit",
    )
    assert plan(r.phone)["rule"]["hour"] == 10
    for client, action in [(r.phone, "pause"), (r.mac, "resume"), (r.phone, "skip")]:
        before = plan(client)
        post(client, {"action": action, "ref": before["ref"]}, key=action)
        after = plan(r.mac)
        assert after["state"] == ("paused" if action == "pause" else "active")
        if action == "skip":
            assert after["next_at"] > before["next_at"]
    with r.app.store.read() as db:
        assert job_tasks.stored(db, ROOM.key, initial["id"]) == TASK
    post(r.mac, {"action": "cancel", "ref": plan(r.phone)["ref"]}, key="cancel")
    assert not r.phone.request("GET", PATH)["data"]["items"]


def facts(r, rid, goals=()):
    with r.app.store.read() as db:
        row = db.execute(
            "SELECT * FROM runs WHERE s=? AND id=?", (ROOM.key, rid)
        ).fetchone()
        data = projection.describe(db, row, {"steps": [], "goals": goals})
    observer = scoped(r, "observe")
    entries = observer.request("GET", "/v3/runs/" + ROOM.key)["data"]["items"]
    entry = next(item for item in entries if item["id"] == rid)
    trace = observer.request("GET", f"/v3/traces/{ROOM.key}/{rid}")["data"]
    assert trace["agent_action"] == entry["agent_action"] == data["action"]
    assert "job" not in entry
    for private in (TASK["objective"], TASK["connection"], "秘密结果", ALICE):
        assert private not in str([entries, trace, data])
    return data


@pytest.mark.parametrize("reason", ["answer", "model_unavailable"])
def test_agent_run_separates_creation_execution_and_delivery(delegated, reason):
    r = delegated
    creation = projection.explain(facts(r, r.creation))
    assert "已创建定时委托" in creation and "微信已确认发送确认消息" in creation
    post(r.phone, {"action": "run_now", "ref": plan(r.phone)["ref"]}, key="manual")
    rid = r.mac.request("GET", "/v3/runs/" + ROOM.key)["data"]["items"][0]["id"]
    queued = facts(r, rid)
    assert queued["action"] == "执行定时委托" and queued["execution"] == "处理中"
    assert queued["outputs"] == []
    with r.app.store.write() as db:
        db.execute(
            "UPDATE runs SET state='committed',reason=? WHERE s=? AND id=?",
            (reason, ROOM.key, rid),
        )
        enqueue(db, ROOM.key, rid, r.now[0], "秘密结果")
    assert "排队中" in projection.explain(facts(r, rid))
    deliver(r)
    final = projection.explain(facts(r, rid))
    assert ("定时委托已生成答复" if reason == "answer" else "定时委托未完成") in final
    assert "微信已确认发送文字" in final and "提醒" not in final


def test_goal_receipt_identifies_agent_creation_even_after_pause(delegated):
    r = delegated
    post(r.mac, {"action": "pause", "ref": plan(r.mac)["ref"]}, key="hold")
    goal = {
        "kind": "schedule",
        "result": "completed",
        "safe_code": "ok",
        "receipt": "微信已确认",
    }
    summary = projection.explain(facts(r, r.creation, [goal]))
    assert "已创建定时委托，确认消息微信已确认" in summary
    assert "日程之后有变更" in summary and "提醒" not in summary
