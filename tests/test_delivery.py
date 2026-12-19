"""Failure, crash and retry boundaries. Never drive a real WeChat instance."""
import sqlite3
import threading
import time
from unittest.mock import Mock

import httpx
import pytest

from wechat_agent.config import AgentConfig
from wechat_agent.core.session import SessionRuntime
from wechat_agent.core.tools import ToolRegistry
from wechat_agent.gateway.http_server import make_http_server
from wechat_agent.storage.db import Database


@pytest.fixture
def rt(tmp_path):
    config = AgentConfig(data_dir=tmp_path, agent_token="fake-test-token")
    db = Database(config.db_path)
    yield SessionRuntime(config=config, db=db, provider=Mock(), registry=ToolRegistry())
    db.close()


def enqueue(rt, name="a", kind="image", attempts=0, age=0):
    now = time.time() - age
    with rt.db.transaction() as c:
        c.execute("INSERT INTO outbound_commands(command_id,conversation_id,kind,attempts,created_at,updated_at) "
                  "VALUES(?, 'alice', ?, ?, ?, ?)", (name, kind, attempts, now, now))


def row(rt, name="a"):
    with rt.db.read() as c:
        return dict(c.execute("SELECT * FROM outbound_commands WHERE command_id=?", (name,)).fetchone())


def expire(rt):
    with rt.db.transaction() as c:
        c.execute("UPDATE outbound_commands SET lease_until=1 WHERE status='inflight'")


@pytest.mark.parametrize("kind", ["voice", "image", "text", "forward_bundle", "video"])
def test_startup_keeps_lease_and_unconfirmed_legacy_attempt_does_not_replay(rt, kind):
    enqueue(rt, kind=kind)
    enqueue(rt, "b")
    assert rt.poll_next_outbound(0)["id"] == "a"
    with rt.db.transaction() as c:
        c.execute("UPDATE outbound_commands SET updated_at=updated_at-3")
    assert rt.sync_heartbeat(startup=True)["reclaimed"] == 0
    assert row(rt)["status"] == "inflight"
    expire(rt)
    assert rt.poll_next_outbound(0)["id"] == "b"
    assert row(rt)["status"] == "uncertain"
    assert rt.ack_outbound("a", ok=True)
    assert row(rt)["status"] == "sent"
    assert rt.ack_outbound("a", ok=False)
    assert row(rt)["status"] == "sent"


def test_known_failures_and_pre_submit_expiry_share_retry_budget(rt):
    enqueue(rt)
    enqueue(rt, "b")
    first = rt.poll_next_outbound(0, instance_id="one")
    assert first["id"] == "a"
    assert rt.poll_next_outbound(0, instance_id="two") is None
    assert not rt.begin_outbound("a", first["attemptId"], "two")
    expire(rt)
    second = rt.poll_next_outbound(0, instance_id="one")
    assert second["id"] == "a" and first["attemptId"] != second["attemptId"]
    assert not rt.begin_outbound("a", first["attemptId"], "one")
    assert rt.ack_outbound("a", ok=False, attempt_id=first["attemptId"], instance_id="one")
    assert rt.ack_outbound("a", ok=False)  # Legacy failure cannot change a newer lease.
    assert rt.ack_outbound("a", ok=False, attempt_id=second["attemptId"], instance_id="two")
    assert row(rt)["status"] == "inflight"
    assert rt.ack_outbound("a", ok=False, error="before_submit", attempt_id=second["attemptId"], instance_id="one")
    assert rt.poll_next_outbound(0, instance_id="one")["id"] == "a"
    expire(rt)
    assert rt.poll_next_outbound(0, instance_id="one")["id"] == "b"
    assert row(rt)["attempts"] == 3 and row(rt)["status"] == "failed"


def test_lost_ack_after_begin_never_replays(rt):
    enqueue(rt)
    cmd = rt.poll_next_outbound(0, instance_id="one")
    assert rt.begin_outbound("a", cmd["attemptId"], "one")
    assert not rt.begin_outbound("a", cmd["attemptId"], "one")
    expire(rt)
    assert rt.poll_next_outbound(0, instance_id="one") is None
    assert row(rt)["status"] == "uncertain"
    assert rt.ack_outbound("a", ok=True)
    assert row(rt)["status"] == "sent"


@pytest.mark.parametrize("kind,error", [("forward_bundle", "group_forward_fallback_failed"),
                                        ("image_batch", "partial"), ("text", "数据库未确认"),
                                        ("voice", "voice_delivery_uncertain")])
def test_unconfirmed_negative_receipt_is_not_a_safe_retry(rt, kind, error):
    enqueue(rt, kind=kind)
    rt.poll_next_outbound(0)
    rt.ack_outbound("a", ok=False, error=error)
    follow_up = rt.poll_next_outbound(0)
    if kind == "voice":
        assert follow_up["kind"] == "text" and "未确认" in follow_up["text"]
        assert rt.poll_next_outbound(0) is None
    else:
        assert follow_up is None
    assert row(rt)["status"] == "uncertain"


def test_exhausted_or_stale_retries_do_not_block_new_tasks(rt):
    enqueue(rt, "a", attempts=1042)
    enqueue(rt, "b", attempts=1, age=3600)
    enqueue(rt, "c")
    assert rt.poll_next_outbound(0)["id"] == "c"
    for name in ("a", "b"):
        assert row(rt, name)["status"] == "failed"
    for i in range(3):
        if i:
            assert rt.poll_next_outbound(0)["id"] == "c"
        rt.ack_outbound("c", ok=False, error="before_submit")
    assert rt.poll_next_outbound(0) is None
    assert row(rt, "c")["status"] == "failed"


def test_migration_is_repeatable_and_old_inflight_is_not_safe_to_resend(tmp_path):
    cfg = AgentConfig(data_dir=tmp_path, agent_token="test-token")
    with sqlite3.connect(cfg.db_path) as db:
        db.execute("CREATE TABLE outbound_commands(command_id TEXT PRIMARY KEY, conversation_id TEXT,"
                   "kind TEXT, text TEXT, media_url TEXT, media_file TEXT, status TEXT, attempts INT,"
                   "lease_until REAL, last_error TEXT, created_at REAL, updated_at REAL)")
        db.execute("INSERT INTO outbound_commands VALUES('old','bob','image','','','','inflight',1,1,'',1,1)")
    db.close()
    for _ in range(2):
        db = Database(cfg.db_path)
        runtime = SessionRuntime(config=cfg, db=db, provider=Mock(), registry=ToolRegistry())
        assert runtime.poll_next_outbound(0) is None
        assert row(runtime, "old")["status"] == "uncertain"
        db.close()


def test_wire_protocol_only_allows_lease_owner_and_permitted_peer(rt):
    enqueue(rt, "other")
    with rt.db.transaction() as conn:
        conn.execute("UPDATE outbound_commands SET conversation_id='bob'")
    enqueue(rt)
    server = make_http_server(rt, host="127.0.0.1", port=0, allowed_peers=frozenset({"alice"}))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}/wechat/agent/", trust_env=False) as client:
            assert client.post("begin", json={}).status_code == 401
            client.headers["Authorization"] = f"Bearer {rt.config.agent_token}"
            cmd = client.get("next?wait=0&instanceId=one").json()["command"]
            assert cmd["requiresBegin"] and cmd["id"] == "a"
            data = {"commandId": "a", "attemptId": cmd["attemptId"], "instanceId": "one"}
            assert client.post("begin", json=data).json()["ok"]
            assert not client.post("begin", json=data).json()["ok"]
            assert not client.post("result", json={"commandId": "other", "ok": True}).json()["ok"]
            assert client.post("result", json={**data, "ok": True}).json()["ok"]
            assert row(rt)["status"] == "sent" and row(rt, "other")["status"] == "pending"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_heartbeat_only_records_operational_status_and_expires(rt):
    from wechat_agent.core.adapter_status import read_status
    raw = {"adapterVersion": "0123456789abcdef", "wechatLogin": "offline", "listenerActive": True,
           "pendingReceipts": 6, "deliveryProtocol": 2, "receivingPaused": True,
           "selfNick": "private", "selfUsername": "secret", "desktopState": "other"}
    rt.sync_heartbeat(startup=True, adapter=raw)
    with rt.db.read() as conn:
        data = read_status(conn)
        assert data["wechatLogin"] == "offline" and data["listenerActive"]
        assert data["pendingReceipts"] == 6 and data["receivingPaused"]
        assert data["desktopState"] == "unknown" and data["fresh"]
        assert "private" not in str(data) and "secret" not in str(data)
        stale = read_status(conn, now=time.time() + 60)
        assert not stale["fresh"] and stale["wechatLogin"] == "unknown"
    rt.sync_heartbeat(startup=False, adapter={})
    with rt.db.read() as conn:
        assert read_status(conn)["wechatLogin"] == "unknown"


def test_maintenance_holds_leases_without_blocking_receipts_or_staying_paused(rt):
    from wechat_agent.core.adapter_status import pause_claims
    enqueue(rt)
    enqueue(rt, "b")
    assert rt.poll_next_outbound(0)["id"] == "a"
    pause_claims(rt.db, 60)
    assert rt.poll_next_outbound(0) is None
    assert rt.ack_outbound("a", ok=True)
    pause_claims(rt.db, 0)
    assert rt.poll_next_outbound(0)["id"] == "b"


@pytest.mark.parametrize("version", [0, 3, "2", None, True, 2.0, [], {}])
def test_unrecognized_sender_cannot_lease_or_begin_but_can_settle(rt, version):
    from wechat_agent.core.adapter_status import read_status
    enqueue(rt)
    enqueue(rt, "b")
    enqueue(rt, "c")
    first = rt.poll_next_outbound(0, instance_id="one")
    assert rt.begin_outbound("a", first["attemptId"], "one")
    second = rt.poll_next_outbound(0, instance_id="one")
    heartbeat = {"deliveryProtocol": version, "instanceId": "one", "wechatLogin": "online"}
    reply = rt.sync_heartbeat(startup=True, adapter=heartbeat)
    with rt.db.read() as conn:
        status = read_status(conn)
        assert status["protocolCompatible"] is False
        assert status["deliveryProtocol"] not in (1, 2)
    assert reply["deliveryProtocols"] == [1, 2] and reply["protocolCompatible"] is False
    assert rt.poll_next_outbound(0, instance_id="one") is None
    assert not rt.begin_outbound("b", second["attemptId"], "one")
    assert row(rt, "c")["attempts"] == 0
    assert rt.ack_outbound("a", ok=True, instance_id="one", attempt_id=first["attemptId"])
    assert row(rt)["status"] == "sent"
    reply = rt.sync_heartbeat(startup=True, adapter={**heartbeat, "deliveryProtocol": 2})
    assert reply["protocolCompatible"] is True
    assert rt.begin_outbound("b", second["attemptId"], "one")
    assert rt.poll_next_outbound(0, instance_id="one")["id"] == "c"


@pytest.mark.parametrize("extra", [{"wechatLogin": "offline"}, {"receivingPaused": True}])
def test_offline_or_paused_sender_cannot_consume_attempts(rt, extra):
    enqueue(rt)
    rt.sync_heartbeat(startup=True, adapter={"deliveryProtocol": 2, "instanceId": "one", **extra})
    assert rt.poll_next_outbound(0, instance_id="one") is None
    assert row(rt)["attempts"] == 0
    # A fully legacy sender has neither the protocol field nor an instance.
    rt.sync_heartbeat(startup=True, adapter={})
    assert not rt.poll_next_outbound(0)["requiresBegin"]


def test_sender_identity_is_redacted_and_checked_before_lease(rt):
    from wechat_agent.core.adapter_status import read_status
    enqueue(rt)
    instance = "sensitiveName"
    rt.sync_heartbeat(startup=True, adapter={"deliveryProtocol": 2, "instanceId": instance})
    with rt.db.read() as conn:
        status = read_status(conn)
        assert len(status["instanceTag"]) == 12 and instance not in str(status)
        assert status["protocolCompatible"] is True
    assert rt.poll_next_outbound(0, instance_id="other") is None
    assert rt.poll_next_outbound(0) is None
    assert rt.poll_next_outbound(0, instance_id=instance)["id"] == "a"


def test_pause_exclusion_starts_before_submit_and_survives_old_heartbeat(rt):
    from wechat_agent.core.adapter_status import pause_claims
    enqueue(rt)
    cmd = rt.poll_next_outbound(0, instance_id="one")
    pause_claims(rt.db, 60)
    assert not rt.begin_outbound("a", cmd["attemptId"], "one")
    assert row(rt)["delivery_started"] == 0
    pause_claims(rt.db, 0)
    rt.sync_heartbeat(startup=False, adapter={"deliveryProtocol": 99, "instanceId": "one"})
    with rt.db.transaction() as c:
        c.execute("UPDATE kv_state SET updated_at=0 WHERE key='adapter:status'")
    assert not rt.begin_outbound("a", cmd["attemptId"], "one")
    rt.sync_heartbeat(startup=False, adapter={"deliveryProtocol": 2, "instanceId": "one"})
    assert rt.begin_outbound("a", cmd["attemptId"], "one")


def test_bad_text_input_is_distinct_from_login_and_redacts_driver_details(rt):
    from wechat_agent.core.adapter_status import read_status
    from wechat_agent.observability.events import code
    for value in ("text_input_empty","text_input_focus","text_input_draft","text_input_missing",
                  "text_input_changed","text_window_blocked","group_msg_unverified","sent","private"):
        rt.sync_heartbeat(startup=False,adapter={"textInput":value,"wechatLogin":"online"})
        with rt.db.read() as c:
            status=read_status(c)
            assert status["textInput"] == (value if value!="private" else "unknown")
            assert status["wechatLogin"] == "online"
            assert read_status(c,now=time.time()+60)["textInput"]=="unknown"
        if value not in {"sent","private"}:
            assert code(value)==value
    enqueue(rt,"blocked","text")
    enqueue(rt,"next","text")
    assert rt.poll_next_outbound(0)["id"]=="blocked"
    rt.ack_outbound("blocked",ok=False,error="text_input_draft")
    assert row(rt,"blocked")["status"]=="failed"
    assert rt.poll_next_outbound(0)["id"]=="next"


def test_driver_reports_possible_text_submit_as_uncertain_not_retry(rt):
    for n,reason in enumerate(["group_msg_unverified","已尝试发送但结果未确认，为避免重复发送不再自动重试"]):
        key=str(n)
        enqueue(rt,key,"text")
        assert rt.poll_next_outbound(0)["id"]==key
        rt.ack_outbound(key,ok=False,error=reason)
        assert row(rt,key)["status"]=="uncertain"
        assert rt.poll_next_outbound(0) is None


def test_legacy_driver_exhausted_retries_does_not_block_next_group_message(rt):
    enqueue(rt,"old","text")
    enqueue(rt,"new","text")
    assert rt.poll_next_outbound(0)["id"]=="old"
    rt.ack_outbound("old",ok=False,error="发送失败：多次重试未完成（最后一次卡在：输入框没定位到（主窗可能不在聊天页））")
    assert row(rt,"old")["status"]=="failed" and row(rt,"old")["attempts"]==1
    assert row(rt,"old")["last_error"]=="text_input_retries_exhausted"
    assert rt.poll_next_outbound(0)["id"]=="new"


def test_modal_stops_new_work_and_begin_but_preserves_receipts_and_recovers(rt):
    from wechat_agent.core.adapter_status import read_status
    for name in ("a", "b", "c"):
        enqueue(rt, name, "text")
    lease = lambda:rt.poll_next_outbound(0, instance_id="sender")
    a = lease()
    assert rt.begin_outbound("a", a["attemptId"], "sender")
    b = lease()
    facts = dict(instanceId="sender", deliveryProtocol=2, wechatLogin="online", listenerActive=True,
                 wechatWindow="blocked", systemFreeMiB=2045)
    rt.sync_heartbeat(startup=False, adapter=facts)
    with rt.db.read() as c:
        status = read_status(c)
        assert status["wechatLogin"] == "online" and status["listenerActive"]
        assert status["wechatWindow"] == "blocked" and status["systemFreeMiB"] == 2045
        assert not status["receivingPaused"]
        stale = read_status(c, now=time.time()+60)
        assert stale["wechatWindow"] == "unknown" and stale["systemFreeMiB"] is None
    assert not rt.begin_outbound("b", b["attemptId"], "sender")
    assert lease() is None and row(rt, "c")["attempts"] == 0
    assert rt.ack_outbound("a", ok=True, attempt_id=a["attemptId"], instance_id="sender")
    assert row(rt)["status"] == "sent"
    rt.sync_heartbeat(startup=False, adapter=dict(facts, wechatWindow="enabled", systemFreeMiB=0))
    assert rt.begin_outbound("b", b["attemptId"], "sender")
    assert lease()["id"] == "c"


@pytest.mark.parametrize("free", [-1, True, "1999", 2.4, 2**55, {}, None])
def test_bad_window_or_disk_facts_do_not_block_legacy_or_leak_titles(rt, free):
    from wechat_agent.core.adapter_status import read_status
    enqueue(rt)
    rt.sync_heartbeat(startup=False, adapter=dict(wechatWindow="private title", systemFreeMiB=free))
    with rt.db.read() as c:
        status = read_status(c)
        assert "private" not in str(status)
        assert status["wechatWindow"] == "unknown" and status["systemFreeMiB"] is None
    assert rt.poll_next_outbound(0)["id"] == "a"


def test_recovery_after_long_window_block_does_not_burst_old_group_replies(rt):
    for name in ("wechat-old", "remind-scheduled", "wechat-dm"):
        enqueue(rt, name, "text", age=960)
    with rt.db.transaction() as c:
        c.execute("UPDATE outbound_commands SET conversation_id='g@chatroom' WHERE command_id!='wechat-dm'")
    enqueue(rt, "wechat-new", "text")
    assert rt.poll_next_outbound(0)["id"] == "remind-scheduled"
    assert row(rt, "wechat-old")["last_error"] == "group_reply_expired"
    assert row(rt, "wechat-old")["status"] == "failed" and row(rt, "wechat-old")["attempts"] == 0
    assert rt.poll_next_outbound(0)["id"] == "wechat-dm"
    assert rt.poll_next_outbound(0)["id"] == "wechat-new"


def test_failed_outbound_removes_phantom_bot_group_message_and_annotates_turn(rt):
    import json

    scope_id = "group:g1@chatroom"
    orig_evt = "evt-unanswered"
    bot_evt = "bot:" + orig_evt
    with rt.db.transaction() as c:
        c.execute(
            "INSERT INTO outbound_commands(command_id,conversation_id,kind,text,status,created_at,updated_at,trace_id) "
            "VALUES('cmd-fail','g1@chatroom','text','假装已回过的话','pending',100,100,'tr-1')"
        )
        c.execute(
            "INSERT INTO normalized_messages(event_id,account_id,scope_id,server_msg_id,sender_id,sender_name,"
            "is_bot,msg_type,content,refer_svrid,refer_event_id,refer_summary,mentioned_user_ids_json,"
            "media_id,media_path,media_mime,media_summary,outbound_command_id,source_time,created_at,parser_version) "
            "VALUES(?, '', ?, '', 'bot', 'Bot', 1, 'text', '假装已回过的话', '', '', '', '[]', '', '', '', '', 'cmd-fail', 100, 100, 2)",
            (bot_evt, scope_id),
        )
        c.execute(
            "INSERT INTO group_messages(scope_id,event_id,sender_id,sender_name,content,is_bot,created_at) "
            "VALUES(?, ?, 'bot', 'Bot', '假装已回过的话', 1, 100)",
            (scope_id, bot_evt),
        )
        c.execute(
            "INSERT INTO turns(turn_id,scope_id,context_version,actor_id,actor_name,messages_json,created_at) "
            "VALUES(?, ?, 1, 'u1', 'User1', ?, 100)",
            (
                "turn-" + orig_evt,
                scope_id,
                json.dumps(
                    [
                        {"role": "user", "content": "[User1] 我是谁"},
                        {"role": "assistant", "content": "假装已回过的话"},
                    ],
                    ensure_ascii=False,
                ),
            ),
        )

    cmd = rt.poll_next_outbound(0)
    assert cmd["id"] == "cmd-fail"
    rt.ack_outbound("cmd-fail", ok=False, error="text_input_draft")

    with rt.db.read() as c:
        assert row(rt, "cmd-fail")["status"] == "failed"
        assert c.execute("SELECT 1 FROM group_messages WHERE scope_id=? AND event_id=?", (scope_id, bot_evt)).fetchone() is None
        assert c.execute("SELECT 1 FROM normalized_messages WHERE scope_id=? AND event_id=?", (scope_id, bot_evt)).fetchone() is None
        t_row = c.execute("SELECT messages_json FROM turns WHERE scope_id=? AND turn_id=?", (scope_id, "turn-" + orig_evt)).fetchone()
        msgs = json.loads(t_row["messages_json"])
        assert "微信端发送失败未能送达群内" in msgs[-1]["content"]
