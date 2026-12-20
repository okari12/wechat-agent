"""C05 and O01. Inspect metadata first. Source material always needs a separate audited request."""
import json

import pytest

from wechat_agent.v3.contracts import Message, Rejected

from .support import ALICE, ROOM, ask, deliver
from .test_operator_commands import OTHER, Client
from .test_operator_commands import panel as panel  # noqa: PLC0414 - shared pytest fixture


def scoped(rig, *rights):
    ticket = rig.auth.group_ticket(ROOM, ALICE, set(rights))
    return Client(rig.panel, rig.auth.redeem(ticket, "mac"))


def test_shared_trace_is_bounded_and_contains_no_message_or_identity(panel):
    r = panel
    r.app.receive(ROOM, Message("original-private-id", "private-sender", "秘密材料", r.now[0]))
    run = ask(r, "secret-identifier", "每个月4号要发月报吗", "可以问问负责人。")
    deliver(r)
    observer = scoped(r, "observe")
    for client in (r.mac, r.phone, observer):
        overview = client.show()["data"]["monitor"]
        assert not overview["adapter"]["fresh"] and overview["inbound"] == 2
        runs = client.request("GET", "/v3/runs/"+ROOM.key)["data"]
        assert runs["items"][0]["id"] == run and runs["items"][0]["outcome"] == "confirmed"
        stages = client.request("GET", f"/v3/traces/{ROOM.key}/{run}")["data"]
        assert stages["delivery"][0]["state"] == "confirmed" and stages["model_calls"] == 1
        assert any(x["stage"] == "exchange" for x in stages["trace"])
        text = json.dumps([overview,runs,stages], ensure_ascii=False)
        assert not any(s in text for s in ("secret-identifier", "private", "秘密材料", ALICE, "发月报"))
    for path in [f"/v3/traces/{OTHER.key}/{run}", "/v3/runs/"+OTHER.key, f"/v3/traces/{ROOM.key}/"+"f"*32]:
        with pytest.raises(Rejected, match="unavailable"):
            observer.request("GET", path)


def test_separate_authorized_history_rechecks_exclusion_and_audits_without_text(panel):
    r = panel
    for i in range(33):
        r.app.receive(ROOM, Message(f"private-key-{i}", ALICE, f"秘密材料{i}", r.now[0]+i))
    viewer = scoped(r, "observe", "history")
    path = "/v3/history/"+ROOM.key
    arg = {"request_id": "read"}
    with pytest.raises(Rejected):
        scoped(r, "observe").request("POST", path, arg)
    with pytest.raises(Rejected):
        viewer.request("POST", "/v3/history/"+OTHER.key, arg)
    batch = viewer.request("POST", path, arg)["data"]
    assert len(batch["items"]) == 30 and batch["items"][0]["text"] == "秘密材料32"
    older = viewer.request("POST", path, {"request_id": "read2", "before": batch["before"]})["data"]
    assert len(older["items"]) == 3 and not older["before"]
    assert "private-key" not in str(batch)
    r.app.exclude(ROOM, "private-key-32")
    assert "秘密材料32" not in str(viewer.request("POST", path, arg))
    with r.app.store.read() as db:
        audit = [tuple(row) for row in db.execute("SELECT * FROM console_operations WHERE operation='history'")]
        assert len(audit)==2 and "秘密材料" not in str(audit) and "private-key" not in str(audit)


def test_revoking_the_phone_revokes_every_route_and_new_session_changes_device_revision(panel):
    r = panel
    devices = r.mac.request("GET", "/v3/devices")
    phone = next(d["id"] for d in devices["data"] if d["audience"] == "phone")
    scoped(r, "observe")
    path = f"/v3/devices/{phone}/revoke"
    with pytest.raises(Rejected, match="stale_revision"):
        r.mac.request("POST", path, {"request_id":"stale", "revision":devices["revision"]})
    current = r.mac.request("GET", "/v3/devices")
    args = {"request_id": "revoke", "revision": current["revision"]}
    first = r.mac.request("POST", path, args)
    assert first == r.mac.request("POST", path, args)
    with pytest.raises(Rejected, match="session_expired"):
        r.phone.show()
    assert r.mac.show()["data"]["enabled"]


def test_cancel_uses_same_submission_gate_and_does_not_delete_accepted_work(panel):
    r = panel
    rid = r.app.receive(ROOM, Message("request", ALICE, "总结今天", r.now[0], True))
    path = f"/v3/runs/{ROOM.key}/{rid}/cancel"
    request = {"request_id":"stop", "revision":r.mac.show()["revision"]}
    with pytest.raises(Rejected):
        scoped(r, "observe").request("POST", path, request)
    r.mac.request("POST", path, request)
    assert r.app.work_one() is None and not r.model.calls
    assert r.app.status(ROOM, ALICE, rid)["state"] == "cancelled"
    assert not r.app.delivery.claim(ROOM, "desk")


def test_traces_support_incremental_pages_without_duplicates_when_new_messages_arrive(panel):
    r = panel
    path = "/v3/runs/"+ROOM.key
    for i in range(32):
        r.app.receive(ROOM, Message(f"input-{i}", ALICE, "项目进度如何", r.now[0], True))
    first = r.mac.request("GET", path)["data"]
    r.app.receive(ROOM, Message("extra", ALICE, "追加信息", r.now[0], True))
    last = r.mac.request("GET", path, {"before": first["before"]})["data"]
    assert len(first["items"]) == 30 and len(last["items"]) == 2
    assert len({k["id"] for k in first["items"]+last["items"]}) == 32


def test_inbound_metadata_links_both_fragments_of_a_burst_to_its_one_run(panel):
    r = panel
    r.app.merge_ms = 1500
    r.app.backfill(ROOM, [Message("old", ALICE, "仅补录", r.now[0]-8000)])
    first = r.app.receive(ROOM, Message("initial", ALICE, "统计一下", r.now[0], True))
    r.now[0] += 100
    assert r.app.receive(ROOM, Message("follow", ALICE, "就看本周", r.now[0])) == first
    recent = r.mac.show()["data"]["monitor"]["recent"]
    assert [v["run"] for v in recent] == [first,first,None]
    assert [v["route"] for v in recent] == ["fragment","direct","history"]
    assert "统计" not in str(recent) and "follow" not in str(recent)
