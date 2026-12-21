"""Exercise the real legacy scheduler's atomic advance and delivery paths in isolation."""

import json

import pytest

from evals.v3.scenarios import FRIDAY
from wechat_agent.core.scheduler import fire_due_reminders
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.scheduling.calendar import stamp

from .test_handoff import ALICE, OLD, PEER, SEC, T, imported, rows
from .test_handoff import legacy as legacy  # noqa: PLC0414 - shared pytest fixture


def add_job(db, text="发月报", spec="daily", at=SEC + 60, owner=ALICE, state="active"):
    rid = db.execute(
        "INSERT INTO reminders(scope_id,conversation_id,creator_id,content,trigger_at,repeat_spec,status,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (OLD, PEER, owner, text, at, spec, state, SEC - 86400, SEC - 86400),
    ).lastrowid
    db.execute("INSERT INTO reminder_requests VALUES(?,?)", ("req-" + str(rid), rid))
    return rid


def seed_deliveries(source):
    phases = ["sent", "inflight", "inflight", "uncertain", "pending", "pending"]
    with source.transaction() as db:
        for i in range(len(phases)):
            add_job(db, text=f"提醒{i}", at=SEC - 60)
    ids = fire_due_reminders(source, now=SEC - 30)
    assert len(ids) == len(phases)
    with source.transaction() as db:
        for i, (key, status) in enumerate(zip(ids, phases)):
            db.execute(
                "UPDATE outbound_commands SET status=?,attempts=?,delivery_started=?,attempt_id=? WHERE command_id=?",
                (status, 0 if i == 4 else 1, int(i != 2), "attempt-" + str(i), key),
            )
        db.execute("INSERT INTO outbound_senders VALUES(?,?,?,?)", (ids[0], "account", "机器人", "demo"))
        db.execute("INSERT INTO voice_deliveries VALUES(?,?,?,?)", (ids[1], OLD, "b", 1))
        db.execute(
            "INSERT INTO inbox_tasks(task_id,event_id,scope_id,payload_json,status,created_at,updated_at)"
            " VALUES('task','b',?,'{}','running',?,?)",
            (OLD, SEC - 60, SEC - 30),
        )
    return ids


def test_every_previous_delivery_preserves_its_phase_and_next_occurrence_is_a_different_record(legacy):
    _old, source = legacy
    ids = seed_deliveries(source)
    with imported(legacy) as (db, receipt):
        assert dict(rows(db, "SELECT command,phase FROM migration_dispatch")) == dict(
            zip(ids, ["confirmed", "uncertain", "not_started", "uncertain", "not_started", "uncertain"])
        )
        assert rows(db, "SELECT attempt FROM migration_dispatch WHERE command=?", (ids[2],)) == [("attempt-2",)]
        assert receipt["uncertain"] == 3 and receipt["not_started"] == 2 and receipt["confirmed"] == 1
        assert rows(db, "SELECT outcome FROM migration_sources WHERE source_table='voice_deliveries'") == [
            ("uncertain",)
        ]
        assert rows(db, "SELECT outcome FROM migration_sources WHERE source_table='inbox_tasks'") == [
            ("held:in_progress",)
        ]
        assert rows(db, "SELECT state,count(*) FROM jobs GROUP BY state ORDER BY state") == [
            ("active", 1),
            ("paused", 5),
        ]
        assert rows(db, "SELECT text FROM jobs WHERE state='active'") == [("提醒0",)]
        assert rows(db, "SELECT DISTINCT next_at FROM jobs") == [(T + 86_340_000,)]
        assert rows(db, "SELECT count(*) FROM migration_sources WHERE source_table='reminder_requests'") == [(6,)]
        assert not rows(db, "SELECT * FROM outbox") and not rows(db, "SELECT * FROM runs")
    with source.transaction() as db:
        assert len(rows(db, "SELECT * FROM outbound_commands WHERE status='pending'")) == 2


def test_only_authorized_valid_future_rules_are_active_and_stable_across_rehearsals(legacy):
    _old, source = legacy
    end = stamp(FRIDAY.replace(day=31))
    with source.transaction() as db:
        for text, spec, at in [
            ("周一", "weekly", SEC + 3 * 86400),
            ("月末", "monthly:last", end // 1000),
            ("一次", "", SEC + 17),
            ("月初", "monthly:1", end // 1000 + 86400),
        ]:
            add_job(db, text, spec, at)
        add_job(db, "已过期", "", SEC - 1)
        add_job(db, "没授权", "weekly", SEC + 86400, "bob")
        add_job(db, "没到日期", "monthly:4", SEC + 86400)
        add_job(db, "撤销", "", state="cancelled")
        add_job(db, "已发送", "", state="fired")
        add_job(db, "非法", "bad")
        add_job(db, "月末", "monthly:last", end // 1000)
        db.execute(
            "INSERT INTO group_settings(scope_id,conversation_id,reminder_user_limit,reminder_group_limit,"
            "auto_memory_user_limit,disabled_tools_json,digest_time,updated_at)"
            " VALUES(?,?,10,30,2,?,'21:00',?)",
            (OLD, PEER, json.dumps(["read_url", "send_sticker"]), SEC),
        )
    with imported(legacy) as (db, _receipt):
        jobs = rows(db, "SELECT id,text,rule,next_at,state FROM jobs ORDER BY id")
        active = {text: (json.loads(rule), at) for _, text, rule, at, state in jobs if state == "active"}
        assert set(active) == {"周一", "月末", "一次", "月初"}
        assert active["周一"][0]["weekday"] == 1 and active["月初"][0]["day"] == 1
        assert active["月末"] == ({"kind": "monthly", "day": "last", "hour": 21, "minute": 0}, end)
        assert active["一次"][1] == T + 17000
        assert rows(db, "SELECT per_member,per_scope FROM schedule_settings") == [(10, 30)]
        assert rows(db, "SELECT personal_facts FROM usage_policy") == [(2,)]
        assert {"shares", "stickers"} <= {r[0] for r in rows(db, "SELECT name FROM features WHERE NOT enabled")}
        assert rows(db, "SELECT outcome FROM migration_sources WHERE source_table='group_digest'") == [
            ("held:missing_owner",)
        ]
        assert not rows(db, "SELECT * FROM jobs WHERE period!=''")
        mappings = rows(db, "SELECT * FROM migration_sources ORDER BY s,source_table,source_key")
    with imported(legacy, name="again") as (db, _):
        assert rows(db, "SELECT id,text,rule,next_at,state FROM jobs ORDER BY id") == jobs
        assert rows(db, "SELECT * FROM migration_sources ORDER BY s,source_table,source_key") == mappings


@pytest.mark.parametrize("disabled", ['["add_reminder"]', '["unsupported"]', '{"broken":1}'])
def test_disabled_or_unrecognized_policy_cannot_restart_legacy_jobs(legacy, disabled):
    _old, source = legacy
    with source.transaction() as db:
        add_job(db)
        db.execute(
            "INSERT INTO group_settings(scope_id,conversation_id,disabled_tools_json,updated_at) VALUES(?,?,?,?)",
            (OLD, PEER, disabled, SEC),
        )
    with imported(legacy) as (db, _):
        assert not rows(db, "SELECT * FROM jobs WHERE state='active'")
        assert rows(db, "SELECT outcome FROM migration_sources WHERE source_table='reminders'")[0][0].startswith(
            "held:"
        )


def test_crossed_sender_identity_fails_closed(legacy):
    _old, source = legacy
    seed_deliveries(source)
    with source.transaction() as db:
        db.execute("UPDATE outbound_senders SET account_id='other'")
    with pytest.raises(Rejected, match="binding"), imported(legacy):
        pass
