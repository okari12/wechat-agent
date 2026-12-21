"""O02. Buffer native rows without a running service, then reconcile only verified aliases."""

from contextlib import contextmanager
from dataclasses import replace

import httpx
import pytest

from adapters.windows_wechat.v3.inbound import Inbox
from adapters.windows_wechat.v3.messages import row_key, source_key
from evals.v3.desktop_fixture import Chat, row
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.delivery.device import Device
from wechat_agent.v3.handoff import rollback

from .http_support import running_gateway
from .test_handoff import ROOM, SEC, rows
from .test_handoff import legacy as legacy  # noqa: PLC0414 - shared pytest fixture
from .test_handoff_return import freeze, switched


class Reader(Chat):
    def __init__(self):
        super().__init__()
        self.account = ROOM.account
        self.members[0]["username"] = self.account

    def get_groups(self):
        return [dict(super().get_groups()[0], username=ROOM.peer)]

    def get_messages(self, peer, limit):
        assert peer == ROOM.peer
        return sorted(self.rows, key=lambda r: r["sort_seq"], reverse=True)[:limit]


def native(text, local, server, **kw):
    return row(text, local_id=local, server_id=server, sort_seq=local, create_time=SEC, **kw)


def buffered(root):
    chat = Reader()
    chat.rows.append(native("已在旧库", 1, 100))
    with Device(root, None, ROOM, "desk") as device:
        inbox = Inbox(device, chat)
        assert inbox.scan() == 0
        chat.rows.extend([native("确认晚到", 2, 0), native("同一秒的下一条", 3, 282)])
        chat.rows[1]["sort_seq"] = 3
        assert inbox.scan() == 2
        keys = [row_key(r) for r in chat.rows[1:]]
        chat.rows[1]["server_id"] = 281
        assert inbox.scan() == 0 and device.counters()["pending"] == 2
    return chat, keys


@contextmanager
def drained(legacy):
    root = legacy[0].parent / "journal"
    chat, keys = buffered(root)
    with (
        switched(legacy) as (app, _now),
        running_gateway(app, register=False) as http,
        Device(root, http, ROOM, "desk") as device,
    ):
        device.heartbeat(read="ok", desktop="receive_only", rejected=0)
        assert Inbox(device, chat).scan() == 0
        post = device.post
        def lose_response(path, body):
            post(path, body)
            raise httpx.ReadTimeout("ack lost")
        device.post = lose_response
        with pytest.raises(httpx.ReadTimeout):
            device.upload()
        device.post = post
        assert device.upload() == 2 and not device.counters()["pending"]
        assert not app.work_one()
        yield app, device, chat, keys


def test_device_delta_survives_restart_and_lost_response_with_legacy_identity(legacy):
    from wechat_agent.v3.handoff.device_log import capture

    old, _ = legacy
    with drained(legacy) as (app, device, chat, keys):
        proof = capture(device, chat, keys)
        assert "同一秒" not in repr(proof)
        app.exclude(ROOM, keys[0])
        snap, seal = freeze(app)
    target = old.parent / "return"
    result = rollback.reconcile(old, snap, target, expected=seal, origins=proof)
    assert result["new_events"] == result["native_events"] == 2
    with rollback.inspect(target, expected=result["seal"]) as db:
        original = [("wechat:a:" + str(SEC) + ":" + str(i), str(i + 279)) for i in (2, 3)]
        for table in ("inbound_events", "normalized_messages"):
            assert (
                rows(db, f"SELECT event_id,server_msg_id FROM {table} WHERE server_msg_id IN ('281','282') ORDER BY 1")
                == original
            )
        assert rows(db, "SELECT COUNT(*) FROM forgotten_sources WHERE source_event_id=?", (original[0][0],)) == [(1,)]
        assert rows(db, "SELECT COUNT(*) FROM handoff_events WHERE added=1") == [(2,)]
        assert not rows(db, "SELECT 1 FROM scopes WHERE enabled")
        assert not rows(db, "SELECT 1 FROM inbox_tasks")


def test_frozen_delta_without_device_still_counts_missing_proof(legacy):
    with drained(legacy) as (app, *_):
        snap, seal = freeze(app)
    old, _ = legacy
    receipt = rollback.reconcile(old, snap, old.parent / "return", expected=seal)
    assert receipt["new_events"] == 2 and receipt["native_events"] == 0


def test_no_native_keys_taken_from_an_undrained_or_wrong_device(tmp_path):
    from wechat_agent.v3.handoff.device_log import capture

    chat, keys = buffered(tmp_path)
    with Device(tmp_path, None, ROOM, "desk") as device:
        with pytest.raises(Rejected, match="device_not_drained"):
            capture(device, chat, keys)
        chat.account = "changed"
        with pytest.raises(Rejected, match="wrong_account"):
            capture(device, chat, keys)


@pytest.mark.parametrize("fault", ["missing_server", "wrong_alias", "gap", "tie", "truncated", "changed_login"])
def test_incomplete_or_changed_device_cannot_produce_any_proof(legacy, fault):
    from wechat_agent.v3.handoff.device_log import capture

    with drained(legacy) as (_app, device, chat, keys):
        if fault == "missing_server":
            chat.rows[1]["server_id"] = 0
        elif fault == "wrong_alias":
            chat.rows[2]["server_id"] = 288
        elif fault == "gap":
            chat.rows.append(native("未读取", 4, 283))
        elif fault == "tie":
            chat.rows.append(dict(native("同序号未读取", 4, 283), sort_seq=3))
        elif fault == "changed_login":
            read = chat.get_messages

            def switch(*args, **kwargs):
                chat.account = "changed"
                return read(*args, **kwargs)

            chat.get_messages = switch
        with pytest.raises(Rejected):
            capture(device, chat, keys, limit=1 if fault == "truncated" else 32)


@pytest.mark.parametrize(
    "fault", ["missing", "duplicate", "wrong_scope", "wrong_actor", "wrong_time", "wrong_server", "conflict"]
)
def test_native_records_are_rechecked_against_frozen_scope_and_legacy_id(legacy, fault):
    from wechat_agent.v3.handoff.device_log import capture

    old, _source = legacy
    with drained(legacy) as (app, device, chat, keys):
        a, b = capture(device, chat, keys)
        snap, seal = freeze(app)
    proof = {
        "missing": [a],
        "duplicate": [a, a, b],
        "wrong_scope": [a, replace(b, scope="different")],
        "wrong_actor": [a, replace(b, actor="bob")],
        "wrong_time": [a, replace(b, created=str(SEC + 1))],
        "wrong_server": [a, replace(b, server="281")],
        "conflict": [a, replace(b, local=a.local)],
    }[fault]
    target = old.parent / "return"
    with pytest.raises(Rejected):
        rollback.reconcile(old, snap, target, expected=seal, origins=proof)
    assert not target.exists()


def test_original_reply_ids_match_local_first_and_imported_sources(legacy):
    from wechat_agent.v3.handoff.device_log import capture

    old, _ = legacy
    with drained(legacy) as (app, device, chat, keys):
        for i, target in enumerate([281, 100], 4):
            xml = f"<appmsg><type>57</type><title>追问</title><refermsg><svrid>{target}</svrid></refermsg></appmsg>"
            chat.rows.append(native(xml, i, 279 + i, type="引用"))
            keys.append(source_key(str(279 + i)))
        assert Inbox(device, chat).scan() == device.upload() == 2
        proof = capture(device, chat, keys)
        snap, seal = freeze(app)
    folder = old.parent / "return"
    result = rollback.reconcile(old, snap, folder, expected=seal, origins=proof)
    with rollback.inspect(folder, expected=result["seal"]) as db:
        assert rows(
            db, "SELECT refer_event_id,refer_svrid FROM normalized_messages WHERE content='追问' ORDER BY id"
        ) == [(f"wechat:a:{SEC}:2", "281"), ("a", "100")]


def test_ambiguous_device_id_reused_after_rollback_is_rejected(legacy):
    from wechat_agent.v3.handoff.device_log import capture

    old, _ = legacy
    with drained(legacy) as (app, device, chat, keys):
        snap, seal = freeze(app)
        a, b = capture(device, chat, keys)
        # The V2 event ID ignored the shard, so even different slots may collide.
        from wechat_agent.v3.contracts import digest

        duplicate = replace(b, shard="other", local=a.local, slot=digest("slot", "other", a.local, a.created))
        with pytest.raises(Rejected, match="device_alias_conflict"):
            rollback.reconcile(old, snap, old.parent / "return", expected=seal, origins=[a, duplicate])


def test_requested_identifiers_come_only_from_the_bound_frozen_scope(legacy):
    from wechat_agent.v3.handoff.device_log import requested

    from .test_handoff import OTHER

    with drained(legacy) as (app, _device, _chat, keys):
        snap, seal = freeze(app)
        assert set(requested(snap, ROOM, expected=seal)) == set(keys)
        with pytest.raises(Rejected):
            requested(snap, OTHER, expected=seal)
        with pytest.raises(Rejected):
            requested(snap, ROOM, expected="0" * 64)


def test_device_which_resumed_uploads_during_inspection_is_not_frozen(legacy):
    from wechat_agent.v3.contracts import Message
    from wechat_agent.v3.handoff.device_log import capture

    with drained(legacy) as (_app, device, chat, keys):
        read = chat.get_messages

        def enqueue(*args, **kw):
            device.stage(Message("fresh", "alice", "新消息", SEC * 1000))
            return read(*args, **kw)

        chat.get_messages = enqueue
        with pytest.raises(Rejected, match="device_not_drained"):
            capture(device, chat, keys)
        assert device.counters()["pending"] == 1
