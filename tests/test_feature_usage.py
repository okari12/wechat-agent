"""Feature volume has three distinct entry points. No event data leaves the report."""
import json
import time

import pytest

from wechat_agent.config import AgentConfig
from wechat_agent.storage.db import Database


@pytest.fixture
def fixture(tmp_path):
    cfg = AgentConfig(data_dir=tmp_path)
    db = Database(cfg.db_path)
    now = time.time()
    with db.transaction() as c:
        for i, kind, enabled, days_ago in [(1, "group", 1, 0), (2, "group", 0, 0), (3, "dm", 1, 0),
                                           (4, "group", 1, 8)]:
            peer = f"private-peer-{i}"
            scope = kind + ":" + peer
            when = now - 1 - days_ago * 86400
            c.execute("INSERT INTO scopes(scope_id,scope_type,conversation_id,enabled,updated_at)"
                      " VALUES(?,?,?,?,?)", (scope, kind, peer, enabled, when))
            for j, payload in enumerate([{"is_command": True, "text": "/帮助 private-text"},
                                         {"is_command": False, "text": "/提醒 not-a-command"},
                                         {"auto_url": "private-url"}, {"planner_trigger": "ambient_bubble"},
                                         {"planner_trigger": "group_repeater"}, {"planner_trigger": "private-name"}]):
                event = f"private-{i}-{j}"
                c.execute("INSERT INTO inbound_events(event_id,scope_id,received_at) VALUES(?,?,?)",
                          (event, scope, when))
                c.execute("INSERT INTO inbox_tasks(task_id,event_id,scope_id,payload_json,created_at,updated_at)"
                          " VALUES(?,?,?,?,?,?)", (event, event, scope, json.dumps(payload), when, when))
            calls = [{"id": str(i), "function": {"name": n, "arguments": json.dumps({"skill_name": key})}}
                     for i, (n, key) in enumerate([("read_skill", "group_games"), ("read_skill", "private-skill"),
                                                   ("url_summary", ""), ("read_url", ""), ("private-tool", "")])]
            messages = [{"role": "user", "tool_calls": calls}, {"role": "assistant", "tool_calls": calls},
                        {"role": "tool", "tool_call_id": "2", "content": '{"ok":true}'},
                        {"role": "tool", "tool_call_id": "3", "content": '{"ok":false}'}]
            c.execute("INSERT INTO turns(turn_id,scope_id,context_version,actor_id,actor_name,messages_json,created_at)"
                      " VALUES(?,?,1,'a','private-name',?,?)", (event, scope, json.dumps(messages), when))
            c.execute("INSERT INTO outbound_commands (command_id,conversation_id,kind,text,created_at,updated_at) "
                      "VALUES(?,?,'text','private-text',?,?)", ("remind-"+str(i), peer, when, when))
    yield cfg, db
    db.close()


def test_reports_only_authorized_anonymous_aggregates(fixture):
    from wechat_agent.observability.feature_usage import report
    cfg, _db = fixture
    result = report(cfg, days=7)
    assert result["groups"] == 2 and result["coverage"]["inbound"] == 6
    assert result["coverage"]["turns"] == 1 and result["coverage"]["tasks"] == 6
    assert result["coverage"]["with_trace_id"] == 0
    features = result["features"]
    assert features["help"]["commands"] == 1
    assert features["reminder"]["commands"] == 0 and features["reminder"]["background"] == 1
    assert features["read_url"]["tools"] == 2 and features["read_url"]["background"] == 1
    assert features["read_url"]["tools_ok"] == 1
    assert features["proactive"]["background"] == 2
    assert result["skill_requests"] == {"group_games": 1}
    assert "private" not in json.dumps(result)
    assert report(cfg, days=30)["features"]["read_url"]["tools"] == 4
    assert not (cfg.data_dir / "traces.sqlite3").exists()


def test_ignores_uncommitted_disabled_or_bad_rows(fixture):
    from wechat_agent.observability.feature_usage import report
    cfg, db = fixture
    with db.transaction() as c:
        c.execute("UPDATE inbox_tasks SET payload_json='bad'")
        assert report(cfg, days=7)["features"]["help"]["commands"] == 1
    result = report(cfg, days=7)
    assert result["coverage"]["invalid_rows"] == 6
    assert result["features"]["help"]["commands"] == 0
    with db.transaction() as c:
        c.execute("UPDATE scopes SET enabled=0")
    assert report(cfg, days=7)["groups"] == 0
    for bad in (-1, 0, 31, True):
        with pytest.raises(ValueError):
            report(cfg, days=bad)


def test_anonymous_cli(fixture, capsys, tmp_path):
    from scripts.feature_usage import main
    cfg, _db = fixture
    assert main(["--data-dir", str(cfg.data_dir), "--days", "7"]) == 0
    result = capsys.readouterr().out
    assert "private" not in result and json.loads(result)["coverage"]["tasks"] == 6
    missing = tmp_path / "absent"
    with pytest.raises(SystemExit):
        main(["--data-dir", str(missing)])
    assert not missing.exists()


def test_counts_only_live_matching_tasks_and_last_digest(fixture):
    from wechat_agent.observability.feature_usage import report
    cfg, db = fixture
    with db.transaction() as c:
        c.execute("UPDATE inbound_events SET ingest_mode='backfill' WHERE event_id LIKE '%-2'")
        c.execute("UPDATE inbox_tasks SET scope_id='group:private-peer-4' WHERE task_id LIKE '%-3'")
        c.execute("UPDATE inbound_events SET trace_id='private-trace-'||event_id")
        c.execute("INSERT INTO kv_state SELECT 'digest:started:'||scope_id,'private-date',updated_at FROM scopes")
        c.execute("UPDATE inbox_tasks SET payload_json=? WHERE task_id LIKE '%-0'",
                  (json.dumps({"is_command": True, "text": "/soup"}),))
    result = report(cfg)
    assert result["coverage"]["inbound"] == result["coverage"]["with_trace_id"] == 5
    assert result["coverage"]["tasks"] == 4
    features = result["features"]
    assert features["group_digest"]["background"] == features["proactive"]["background"] == 1
    assert features["turtle_soup"]["commands"] == 1 and not features["read_url"]["background"]
    assert "private" not in json.dumps(result)


def test_broken_turn_and_duplicate_results(fixture):
    from wechat_agent.observability.feature_usage import report
    cfg, db = fixture
    with db.transaction() as c:
        c.execute("UPDATE turns SET messages_json='{}'")
    assert report(cfg)["coverage"]["invalid_rows"] == 1
    msgs = [None, {"role": "assistant", "tool_calls": [
        {"id": [], "function": {"name": {}}}, {"id": "1", "function": {"name": "read_skill", "arguments": []}}
    ]}] + [{"role": "tool", "tool_call_id": "1", "content": '{"ok":true}'}] * 2
    with db.transaction() as c:
        c.execute("UPDATE turns SET messages_json=?", (json.dumps(msgs),))
    result = report(cfg)
    assert result["skill_requests"] == {}
    assert result["features"]["read_skill"]["tools_ok"] == 1
