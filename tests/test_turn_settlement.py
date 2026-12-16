"""A failed publication must not lose the leader or permanently claim queued prompts."""
import json
import time

import pytest

from test_session_hooks import make, message, fail

GROUP = "group:g@chatroom"


def queued(rt, *, task="next", scope=GROUP, sender="alice", payload=None):
    body = {"sender_id": sender, "text": "等会还有一个问题"} if payload is None else payload
    with rt.db.transaction() as conn:
        conn.execute("INSERT INTO inbox_tasks(task_id,event_id,scope_id,payload_json,created_at,updated_at)"
                     " VALUES(?,?,?,?,?,?)", (task, "ev-" + task, scope, json.dumps(body), time.time(), time.time()))


def tasks(rt):
    with rt.db.read() as c:
        return {r["event_id"]: (r["status"], r["error"]) for r in c.execute("SELECT * FROM inbox_tasks")}


@pytest.mark.parametrize("phase", ["generation", "render", "enqueue", "history", "setup"])
def test_follower_is_released_on_every_failure_and_no_raw_error_is_retained(make, monkeypatch, phase):
    rt = make()
    rt.set_group_enabled("g@chatroom", True)
    queued(rt)
    queued(rt, task="different", sender="bob")
    queued(rt, task="remote", scope="group:b@chatroom")
    with monkeypatch.context() as patch:
        if phase == "generation":
            patch.setattr(rt.agent_loop, "run", fail)
        if phase == "render":
            patch.setattr("wechat_agent.core.session.render_reply", fail)
        if phase == "enqueue":
            patch.setattr(rt, "_enqueue_outbound_in_tx", fail)
        if phase == "history":
            patch.setattr(rt, "_record_bot_silver_in_tx", fail)
        if phase == "setup":
            patch.setattr(rt.coalescer, "begin_inflight_turn", fail)
        with pytest.raises(RuntimeError, match="private-content"):
            rt.handle_event(message("first", "相同问题需要重试", group=True))
    assert not rt.coalescer._inflight_turns
    states = tasks(rt)
    assert states["first"][0] == "failed" and "private-" not in str(states)
    assert states["ev-next"] == states["ev-different"] == states["ev-remote"] == ("pending", "")
    with rt.db.read() as c:
        for table in ("outbound_commands", "turns", "group_messages"):
            extra = " WHERE is_bot=1" if table == "group_messages" else ""
            assert not c.execute("SELECT 1 FROM " + table + extra).fetchone()
    again = rt.handle_event(message("again", "相同问题需要重试", group=True))
    assert again.reason == "agent_replied" and len(again.outbound_ids) == 1
    assert tasks(rt)["ev-next"] == ("done", "batched_single_flight")
    assert tasks(rt)["ev-different"] == tasks(rt)["ev-remote"] == ("pending", "")


def test_serviced_batch_is_not_reopened_if_notification_throws(make, monkeypatch):
    rt = make()
    rt.set_group_enabled("g@chatroom", True)
    queued(rt)
    monkeypatch.setattr(rt, "_notify_outbound", fail)
    result = rt.handle_event(message("first", "合并这条", group=True))
    assert result.outbound_ids and tasks(rt)["first"] == ("done", "")
    assert tasks(rt)["ev-next"] == ("done", "batched_single_flight")
    assert rt.poll_next_outbound(0)["id"] == result.outbound_ids[0]
    assert rt.poll_next_outbound(0) is None


def test_corrupt_legacy_task_does_not_abort_or_attach_to_another_turn(make):
    rt = make()
    rt.set_group_enabled("g@chatroom", True)
    queued(rt, payload=[])
    queued(rt, task="special", payload={"text": "不要合并", "sender_id": "alice", "is_special": True})
    result = rt.handle_event(message("first", "新消息", group=True))
    assert result.outbound_ids
    assert tasks(rt)["ev-next"] == tasks(rt)["ev-special"] == ("pending", "")


def test_aborted_outer_transaction_does_not_keep_a_voice_file(tmp_path, monkeypatch, make):
    from dataclasses import replace
    from test_voice_session import voice_call, wav
    from wechat_agent.providers.dashscope_voice import DashScopeVoice
    rt = make()
    rt.speech.config = replace(rt.speech.config, dashscope_api_key="dummy")
    rt.provider.chat.return_value = voice_call()
    monkeypatch.setattr(DashScopeVoice, "synthesize", lambda *a, **kw: wav())
    with pytest.raises(ValueError):
        with rt.db.transaction():
            assert rt.handle_event(message("first", "给我发语音")).outbound_ids
            assert list(rt.config.media_dir.glob("voice_*.wav"))
            raise ValueError("abort")
    assert not list(rt.config.media_dir.glob("voice_*.wav"))
    assert not rt.coalescer._inflight_turns and rt.poll_next_outbound(0) is None


def test_startup_handles_claimed_followers_and_corrupt_pending_without_replaying_twice(make):
    rt = make()
    rt.set_group_enabled("g@chatroom", True)
    queued(rt)
    queued(rt, task="broken", payload=["old"])
    queued(rt, task="remote", scope="group:remote@chatroom")
    rt.allowed_peers = {"g@chatroom"}
    with rt.db.transaction() as conn:
        conn.execute("UPDATE inbox_tasks SET status='claimed',error='batched_single_flight' WHERE task_id!='broken'")
    recovered = rt.recover_orphaned_tasks()
    assert len(recovered) == 1 and recovered[0].text == "等会还有一个问题"
    assert tasks(rt)["ev-broken"][0] == "dropped" and tasks(rt)["ev-remote"][0] == "claimed"
    assert rt.recover_orphaned_tasks() == []


def test_released_follower_is_no_longer_linked_to_failed_turn(make, monkeypatch):
    from test_diagnostics import install
    rt = make()
    stream, reader = install(rt)
    queued(rt)
    with rt.db.transaction() as conn:
        conn.execute("INSERT INTO inbound_events(event_id,scope_id,account_id,raw_payload,received_at,trace_id) "
                     "VALUES('ev-next',?,'test','{}',?,?)", (GROUP, time.time(), "a" * 32))
    monkeypatch.setattr(rt.agent_loop, "run", fail)
    with pytest.raises(RuntimeError):
        rt.handle_event(message("first", "第一条", group=True))
    stream.close()
    assert not reader.detail(GROUP, "a" * 32)["leader"]


def test_claim_excludes_other_account_in_same_room(make):
    from dataclasses import replace
    rt = make()
    rt.set_group_enabled("g@chatroom", True)
    for user in ("one", "two"):
        queued(rt, task=user)
        with rt.db.transaction() as c:
            c.execute("INSERT INTO inbound_events(event_id,scope_id,account_id,received_at) VALUES(?,?,?,?)",
                      ("ev-" + user, GROUP, user, time.time()))
    rt.handle_event(replace(message("first", "第一条", group=True), account_id="one"))
    assert tasks(rt)["ev-one"] == ("done", "batched_single_flight")
    assert tasks(rt)["ev-two"] == ("pending", "")


def test_group_prompt_and_output_can_be_retried_after_outer_rollback(make):
    rt = make()
    rt.set_group_enabled("g@chatroom", True)
    with pytest.raises(ValueError):
        with rt.db.transaction():
            assert rt.handle_event(message("first", "今天的天气", group=True)).outbound_ids
            raise ValueError("rollback")
    assert rt.handle_event(message("again", "今天的天气", group=True, user="bob")).outbound_ids
