"""Exercise a return to the real legacy schema with both senders offline."""

import sqlite3
from contextlib import closing, contextmanager

import pytest

from adapters.windows_wechat.v3.messages import source_key
from wechat_agent.v3 import backup
from wechat_agent.v3.app import Application
from wechat_agent.v3.contracts import Message, Rejected
from wechat_agent.v3.handoff import _load
from wechat_agent.v3.persistence.storage import Store

from .support import Model
from .test_handoff import ALICE, OLD, ROOM, SEC, T, rows
from .test_handoff import legacy as legacy  # noqa: PLC0414 - shared pytest fixture
from .test_handoff_jobs import add_job, seed_deliveries


@contextmanager
def switched(legacy):
    old, _source = legacy
    time = [T]
    with closing(Application(old.parent / "isolated", provider=Model(), clock=lambda: time[0])) as app:
        _load(old, app.store, scopes=[ROOM], now=T, personas={}, quotes={(OLD, 1): "b"})
        yield app, time


def freeze(app, name="frozen"):
    snap = app.store.root.parent / name
    receipt = backup.capture(app.store.root, snap)
    return snap, receipt["seal"]


@contextmanager
def returned(old, point, name="return"):
    from wechat_agent.v3.handoff.rollback import inspect, reconcile

    target = old.parent / name
    root, seal = point
    receipt = reconcile(old, root, target, expected=seal)
    with pytest.raises(Rejected, match="isolated"):
        Store(target)
    assert "群友" not in str(receipt) and "alice" not in str(receipt)
    with inspect(target, expected=receipt["seal"]) as db:
        assert rows(db, "PRAGMA foreign_key_check") == []
        assert rows(db, "SELECT enabled FROM scopes") == [(0,)]
        assert not rows(db, "SELECT * FROM outbound_commands WHERE status IN ('pending','inflight')")
        assert not rows(db, "SELECT * FROM inbox_tasks WHERE status IN ('pending','claimed','running')")
        assert not rows(db, "SELECT * FROM reminders WHERE status='active'")
        with pytest.raises(sqlite3.OperationalError):
            db.execute("DELETE FROM scopes")
        yield db, receipt


def test_return_applies_revocation_forgetting_cancel_and_new_events_once(legacy):
    old, source = legacy
    with source.transaction() as db:
        add_job(db)
    with switched(legacy) as (app, time):
        time[0] += 1000
        message = Message(source_key("280"), "bob", "新到的一条", time[0], reply_to=source_key("101"))
        app.receive(ROOM, message)
        app.receive(ROOM, message)
        app.manage(ROOM, ALICE, "cancel-a", {"action": "cancel", "ref": app.jobs(ROOM, ALICE)[0].ref})
        app.exclude(ROOM, source_key("100"))
        app.grant(ROOM, ALICE, set(), denied={"schedule.repeat"})
        point = freeze(app)
    with returned(old, point) as (db, receipt):
        assert receipt["new_events"] == 1 and receipt["revoked"] == 1
        assert not rows(db, "SELECT * FROM member_grants") and not rows(db, "SELECT * FROM memory_items")
        assert not rows(db, "SELECT * FROM turns")
        assert rows(db, "SELECT source_event_id FROM forgotten_sources ORDER BY 1") == [("a",), ("c",)]
        assert rows(db, "SELECT status FROM reminders") == [("cancelled",)]
        assert rows(db, "SELECT context_version FROM scopes") == [(2,)]
        assert rows(db, "SELECT content,refer_event_id FROM normalized_messages ORDER BY id") == [
            ("我喜欢简洁", ""),
            ("好的", "a"),
            ("我喜欢长句", ""),
            ("新到的一条", "b"),
        ]
        assert rows(db, "SELECT COUNT(*) FROM group_messages WHERE content='新到的一条'") == [(1,)]
        assert not rows(db, "SELECT * FROM normalized_messages WHERE scope_id!=?", (OLD,))
        assert rows(db, "SELECT COUNT(*) FROM handoff_events WHERE platform_key=?", (message.key,)) == [(1,)]
    with source.transaction() as db:
        assert rows(db, "SELECT count(*) FROM member_grants") == [(1,)]
        assert rows(db, "SELECT status FROM reminders") == [("active",)]
        assert not rows(db, "SELECT 1 FROM normalized_messages WHERE content='新到的一条'")


def test_unsettled_old_attempts_accept_late_confirmation_only_for_the_same_attempt(legacy):
    old, source = legacy
    ids = seed_deliveries(source)
    with switched(legacy) as (app, _time):
        point = freeze(app)
    with source.transaction() as db:
        db.execute("UPDATE outbound_commands SET status='sent',updated_at=? WHERE command_id=?", (SEC + 1, ids[1]))
    with returned(old, point) as (db, receipt):
        assert receipt["confirmed"] == 2 and receipt["uncertain"] == 2 and receipt["not_started"] == 2
        assert rows(db, "SELECT status FROM outbound_commands WHERE command_id=?", (ids[1],)) == [("sent",)]
        assert rows(db, "SELECT count(*) FROM reminder_requests") == [(6,)]
        assert rows(db, "SELECT count(*) FROM handoff_deliveries") == [(6,)]
        assert not rows(db, "SELECT 1 FROM handoff_deliveries WHERE phase='uncertain' AND attempt=''")
    with source.transaction() as db:
        db.execute("UPDATE outbound_commands SET attempt_id='reused' WHERE command_id=?", (ids[1],))
    with pytest.raises(Rejected, match="diverged"), returned(old, point, "bad"):
        pass
    assert not (old.parent / "bad").exists()


def test_new_receipts_keep_their_occurrence_and_never_requeue(legacy):
    old, source = legacy
    with source.transaction() as db:
        add_job(db, "明天")
        add_job(db, "试验", "", SEC + 121)
    with switched(legacy) as (app, time):
        app.manage(
            ROOM, ALICE, "new", {"action": "create", "text": "巡检", "trigger": {"kind": "every", "minutes": 20}}
        )
        for delay, result in [(60000, "confirmed"), (121000, "uncertain")]:
            time[0] = T + delay
            assert app.register_due() == 1 and app.register_due() == 0
            packet = app.delivery.claim(ROOM, "device")
            assert packet and app.delivery.begin(ROOM, "device", packet.attempt)
            app.delivery.receipt(ROOM, "device", packet.attempt, result)
        point = freeze(app)
        app.delivery.receipt(ROOM, "device", packet.attempt, "confirmed")
        later = freeze(app, "later")
    with returned(old, point) as (db, receipt):
        assert (receipt["confirmed"], receipt["uncertain"]) == (1, 1)
        assert rows(db, "SELECT occurrence,phase FROM handoff_deliveries ORDER BY 1") == [
            (T + 60000, "confirmed"),
            (T + 121000, "uncertain"),
        ]
        assert rows(db, "SELECT trigger_at,status FROM reminders WHERE content='明天'") == [(SEC + 86460, "paused")]
        assert rows(db, "SELECT status FROM reminders WHERE content='试验'") == [("fired",)]
        assert rows(db, "SELECT count(*) FROM handoff_jobs WHERE reason='unsupported'") == [(1,)]
        assert rows(db, "SELECT count(*) FROM handoff_jobs") == [(3,)]
    with returned(old, later, "revised") as (db, receipt):
        assert (receipt["confirmed"], receipt["uncertain"]) == (2, 0)
        assert rows(db, "SELECT COUNT(*) FROM handoff_receipts WHERE attempt=?", (packet.attempt,)) == [(2,)]


def test_missing_bindings_wrong_seal_and_changed_source_cannot_produce_a_return(legacy):
    old, source = legacy
    with switched(legacy) as (app, _time):
        point = freeze(app)
    with pytest.raises(Rejected, match="snapshot"), returned(old, (point[0], "0" * 64), "wrong"):
        pass
    with closing(Application(old.parent / "other", provider=Model())) as app:
        app.configure(ROOM, enabled=True)
        other = freeze(app, "unrelated")
    with pytest.raises(Rejected, match="binding"), returned(old, other, "unrelated-copy"):
        pass
    with source.transaction() as db:
        db.execute("UPDATE normalized_messages SET content='发生改变' WHERE event_id='b'")
    with pytest.raises(Rejected, match="diverged"), returned(old, point, "changed"):
        pass
    assert not any((old.parent / name).exists() for name in ("wrong", "unrelated-copy", "changed"))


def test_new_representable_jobs_are_paused_in_v2_and_no_new_attempts_are_lost(legacy):
    old, _source = legacy
    with switched(legacy) as (app, time):
        app.manage(ROOM, ALICE, "one", {"action": "create", "text": "发月报", "trigger": {"kind": "monthly", "day": 4}})
        app.manage(
            ROOM, ALICE, "two", {"action": "create", "text": "复核", "trigger": {"kind": "at", "after_minutes": 1}}
        )
        time[0] += 60000
        assert app.register_due() == 1
        p = app.delivery.claim(ROOM, "device")
        assert p
        staged = freeze(app)
        assert app.delivery.begin(ROOM, "device", p.attempt)
        submitting = freeze(app, "submitting")
    for i, point in enumerate((staged, submitting)):
        with returned(old, point, "r" + str(i)) as (db, receipt):
            assert rows(db, "SELECT repeat_spec,status FROM reminders ORDER BY content") == [
                ("monthly:4", "paused"),
                ("", "fired"),
            ]
            assert rows(db, "SELECT COUNT(*) FROM reminder_requests") == [(2,)]
            assert rows(db, "SELECT COUNT(*) FROM handoff_attempts WHERE attempt=?", (p.attempt,)) == [(1,)]
            assert receipt["uncertain"] == i and receipt["not_started"] == 1 - i


def test_attempt_and_outcome_must_agree_even_on_a_valid_seal(legacy):
    old, source = legacy
    with source.transaction() as db:
        add_job(db)
    with switched(legacy) as (app, time):
        time[0] += 60000
        app.register_due()
        with app.store.write() as db:
            db.execute("UPDATE outbox SET state='confirmed'")
        point = freeze(app)
    with pytest.raises(Rejected, match="missing_receipt"), returned(old, point):
        pass


def test_more_recent_legacy_forgetting_and_revocation_win_over_a_stale_frozen_copy(legacy):
    old, source = legacy
    with switched(legacy) as (app, _time):
        point = freeze(app)
    with source.transaction() as db:
        db.execute("DELETE FROM member_grants")
        db.execute("INSERT INTO forgotten_sources VALUES(?,?,?)", (OLD, "a", SEC + 1))
    with returned(old, point) as (db, receipt):
        assert receipt["revoked"] == 1
        assert not rows(db, "SELECT * FROM memory_items") and not rows(db, "SELECT * FROM member_grants")
        assert rows(db, "SELECT COUNT(*) FROM forgotten_sources") == [(2,)]


def test_projection_preserves_attachments_restricts_access_and_detects_tamper(legacy):
    from hashlib import sha256

    from wechat_agent.v3.handoff import prepare, rollback

    from .test_handoff import add
    from .test_media import picture

    old, source = legacy
    root = old.parent / "staged-images"
    root.mkdir()
    data = picture()
    path = root / "pic.png"
    path.write_bytes(data)
    with source.transaction() as db:
        add(db, "pic", "902", "[图片]", kind="image", path=str(path))
    snap = old.parent / "media-snapshot"
    seal = prepare(old, snap, scopes=[ROOM], now=T, media_roots={ROOM: root})["seal"]
    with returned(old, (snap, seal)) as (db, receipt):
        assert rows(db, "SELECT media_path FROM normalized_messages WHERE event_id='pic'") == [(str(path),)]
        assert rows(db, "SELECT event_id,sha,state FROM handoff_images") == [("pic", sha256(data).hexdigest(), "ready")]
        assert rows(db, "SELECT seal FROM handoff_parent") == [(seal,)]
    assert path.read_bytes() == data
    dest = old.parent / "return"
    (dest / backup.DATABASE).write_bytes(b"modified")
    with pytest.raises(Rejected, match="return_mismatch"), rollback.inspect(dest, expected=receipt["seal"]):
        pass
    with pytest.raises(Rejected, match="destination"), returned(old, (snap, seal)):
        pass
    assert (dest / backup.DATABASE).read_bytes() == b"modified"
