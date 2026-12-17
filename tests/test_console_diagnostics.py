from datetime import datetime
import json
import time

import pytest

from console_fixtures import panel
from wechat_agent.billing import BEIJING, YUAN
from wechat_agent.console.server import Conflict, PublicError

GROUP = "group:a@chatroom"
OTHER = "group:b@chatroom"


def test_state_reports_distinct_signals_redacts_release_data_and_is_read_only(panel):
    rt = panel.rt
    root = rt.config.data_dir / "deploy_state"
    root.mkdir()
    release = dict(phase="active", target="c"*40, running="b"*40, active="c"*40, adapter="1"*16,
                   previous="a"*40, reason="private-text", extra="private-file")
    (root / "release.json").write_text(json.dumps(release))
    initial = panel.dispatch("load", {})
    assert initial["online"] and initial["summary"]["adapter"]["wechatLogin"] == "unknown"
    assert not initial["summary"]["adapter"]["fresh"]
    assert initial["summary"]["release"]["running"] == "b" * 12
    assert initial["summary"]["release"]["target"] == "c" * 12
    assert initial["summary"]["release"]["adapter"] == "1" * 16
    assert "private-" not in json.dumps(initial)
    assert len(initial["settings"]["peers"]) == 3
    assert initial["summary"]["tts"] and initial["summary"]["admin"]
    assert not initial["summary"]["paused"]
    rt.sync_heartbeat(startup=False, adapter=dict(instanceId="sender", adapterVersion="0"*16, deliveryProtocol=2,
                      wechatLogin="offline", pendingReceipts=1, listenerActive=False, desktopState="available"))
    assert panel.dispatch("state", {})["adapter"]["wechatLogin"] == "offline"
    with rt.db.transaction() as c:
        c.execute("UPDATE kv_state SET updated_at=0 WHERE key='adapter:status'")
    current = panel.dispatch("state", {})
    assert current["state"] == "running" and not current["adapter"]["fresh"]
    assert current["adapter"]["wechatLogin"] == "unknown"
    assert current["adapter"]["pendingReceipts"] == 1
    assert not rt.provider.called
    for bad in ("start", "stop", "exit", "control", "shutdown", "devices", "migrate", "worker", "startup",
                "reboot", "open", "config", "save", "secret", "notify", "dispatch", "__dict__"):
        with pytest.raises(PublicError):
            panel.dispatch(bad, {})


def test_queue_receipts_and_cost_counts_have_no_text_user_or_provider_values(panel):
    now = time.time()
    today = datetime.now(BEIJING).date().isoformat()
    with panel.rt.db.transaction() as c:
        for state in ("sent", "uncertain", "failed", "pending", "inflight"):
            c.execute("INSERT INTO outbound_commands(command_id,conversation_id,text,status,attempts,last_error,"
                      "created_at,updated_at) VALUES(?,?,'private-msg',?,2,'private-reason',?,?)",
                      ("private-"+state,"a@chatroom",state,now-67,now))
        c.execute("INSERT INTO api_usage(day,started,kind,model,nano,scope_id,event_id,persona,status) "
                  "VALUES(?,?,'chat','private-model',?,'private-scope','private-event','','reported')",
                  (today, now, YUAN))
    view = panel.dispatch("state", {})
    assert view["sent"]["text"] == 1 and view["calls"] == 1 and view["daily"][today] == 1
    assert view["queue"]["uncertain"] == view["queue"]["inflight"] == view["queue"]["pending"] == 1
    assert view["queue"]["oldest"] >= 60 and view["queue"]["failed"] == 1
    assert view["queue"]["retries"] == 5
    rows = panel.dispatch("deliveries", {"scope": GROUP})["items"]
    assert len(rows) == 5 and rows[0]["attempts"] == 2
    assert "private-" not in json.dumps([view, rows])
    assert not panel.dispatch("deliveries", {"scope": OTHER})["items"]


def test_trace_queries_require_one_known_scope_and_never_read_other_groups(panel):
    key = "a"*32
    with panel.rt.db.transaction() as c:
        c.execute("INSERT INTO inbound_events(event_id,scope_id,received_at,trace_id,raw_payload)"
                  " VALUES('private-event',?,?,?,'private-data')", (GROUP, time.time(), key))
    for action in ("traces", "detail", "compare", "deliveries"):
        for invalid in ("", "unknown", "group:a", "%", None):
            with pytest.raises(PublicError):
                panel.dispatch(action, {"scope":invalid, "trace":key})
    first = panel.dispatch("traces", {"scope":GROUP})
    assert first["items"][0]["id"] == key and not panel.dispatch("traces", {"scope":OTHER})["items"]
    assert panel.dispatch("detail", {"scope":GROUP, "trace":key})["id"] == key
    with pytest.raises(PublicError):
        panel.dispatch("detail", {"scope":OTHER, "trace":key})
    assert panel.dispatch("compare", {"scope":GROUP, "hours":24})["scanned"] == 1
    assert "private" not in json.dumps(first)
    assert not (panel.rt.config.data_dir / "traces.sqlite3").exists()


def test_video_read_write_uses_existing_live_database_and_does_not_change_runtime(panel):
    from wechat_agent.core.video_limits import read_video_limits
    initial = panel.dispatch("video", {"with_read": True})
    assert not initial["overridden"]
    limits = dict(initial["limits"], video_max_duration_s=333)
    request = dict(limits=limits, with_read=True, read_limits=initial["read_limits"])
    with pytest.raises(Conflict):
        panel.dispatch("video", request)
    saved = panel.dispatch("video", dict(request, revision=initial["revision"]))
    with panel.rt.db.read() as c:
        assert read_video_limits(c,panel.rt.config)[0].video_max_duration_s == 333
    assert saved["overridden"] and saved["limits"] == limits
    for stale in (dict(request, revision=initial["revision"]),
                  dict(reset=True, with_read=True, revision=initial["revision"])):
        with pytest.raises(Conflict):
            panel.dispatch("video", stale)
    assert panel.dispatch("video", {"with_read":True}) == saved
    assert panel.dispatch("video", dict(reset=True, with_read=True, revision=saved["revision"])) == initial


def test_overview_has_anonymous_stage_facts_and_ignores_invalid_release(panel):
    import sqlite3
    from wechat_agent.observability.writer import SCHEMA
    root = panel.rt.config.data_dir
    with sqlite3.connect(root / "traces.sqlite3") as c:
        c.executescript(SCHEMA)
        c.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  ("private-trace","private-span","","model","failed","private-model","timeout",time.time(),
                   203,1,"","","private-version","private-build"))
        c.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  ("a","b","","receipt","sent","voice","",time.time()-86480,1,0,"","","",""))
    c.close()
    (root / "deploy_state").mkdir()
    (root / "deploy_state" / "release.json").write_text('["private-build"]')
    state = panel.dispatch("state", {})
    assert state["release"]["phase"] == "unknown"
    assert list(state["stages"]) == ["model"]
    assert state["stages"]["model"]["reason"] == "timeout"
    assert "private-" not in json.dumps(state)


def test_message_text_requires_explicit_scope_and_omits_forgotten_and_attachment_payloads(panel):
    now = time.time()
    with panel.rt.db.transaction() as c:
        for i in range(23):
            c.execute("INSERT INTO normalized_messages(scope_id,event_id,sender_id,sender_name,content,"
                      "source_time,created_at) VALUES(?,?,'internal-id','Test',?,?,?)",
                      (GROUP, str(i), "body-" + str(i), now, now))
        c.execute("INSERT INTO forgotten_sources VALUES(?,?,?)", (GROUP, "22", now))
        c.execute("INSERT INTO outbound_commands(command_id,conversation_id,kind,text,created_at,updated_at)"
                  " VALUES('demo','a@chatroom','forward_bundle','secret-attachment',?,?)", (now+1, now+1))
    for scope in ("", "unknown"):
        with pytest.raises(PublicError):
            panel.dispatch("messages", dict(scope=scope))
    assert "body-" not in json.dumps(panel.dispatch("state", {}))
    assert not panel.dispatch("messages", dict(scope=OTHER))["items"]
    first = panel.dispatch("messages", dict(scope=GROUP))
    assert len(first["items"]) == 20
    last = panel.dispatch("messages", dict(scope=GROUP, before=first["before"]))
    assert len(last["items"]) == 3 and last["before"] is None
    text = json.dumps([first, last])
    assert "body-22" not in text and "body-21" in text
    assert "internal-id" not in text and "secret-attachment" not in text
    assert sorted(x["text"] for x in first["items"] + last["items"] if x["direction"] == "in") == sorted(
        f"body-{i}" for i in range(22))


def test_system_configuration_projects_only_public_sources_and_bounded_feature_counts(panel):
    view = panel.dispatch("system", {})
    assert view["settings"]["voice_input"]["value"] is True
    assert "agent_token" not in view["settings"]
    assert "private-" not in json.dumps(view)
    data = panel.dispatch("usage", {"days":7})
    assert data["groups"] == 1 and data["days"] == 7 and "features" in data
    assert "private-" not in json.dumps(data)
    for days in (0, 31, True, "today"):
        with pytest.raises(ValueError):
            panel.dispatch("usage", {"days":days})
