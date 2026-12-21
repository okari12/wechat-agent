"""O01. Mac and phone authenticate independently, then share scoped management authority."""
from pathlib import Path

import pytest

from wechat_agent.console.access import IDLE_TTL, mobile_code
from wechat_agent.v3.contracts import Rejected

from .support import ALICE, ROOM


def login(rig):
    from wechat_agent.v3.console.auth import Sessions
    return Sessions(rig.app.store, clock=lambda: rig.now[0]/1000)


def owner(auth):
    return auth.redeem(auth.ticket(), "mac")


def phone(auth):
    seed = b"test-only-mobile-seed-for-console"
    path = auth.home/"mobile.key"
    path.write_bytes(seed)
    path.chmod(0o600)
    return auth.mobile(mobile_code(seed, auth.clock()))


def test_existing_entrypoints_only_and_independent_sessions(rig):
    auth = login(rig)
    ticket = auth.ticket()
    assert not auth.redeem(ticket, "phone")
    mac = auth.redeem(ticket, "mac")
    mobile = phone(auth)
    assert not auth.redeem(ticket, "mac") and not phone(auth)
    assert auth.valid(mac, "mac") and auth.valid(mobile, "phone")
    assert not auth.valid(mac, "phone") and not auth.valid(mobile, "mac")
    assert not (auth.home/"access.sqlite3").exists()
    assert [p.name for p in Path(rig.app.store.root).rglob("*.sqlite3")] == ["v3.sqlite3"]
    with rig.app.store.read() as db:
        first = auth.authority(db, mac, "mac")
        second = auth.authority(db, mobile, "phone")
        assert first.owner and second.owner and first.device != second.device
        assert first.permits(ROOM.key, "settings")
        assert not any(k in str(tuple(r)) for k in (mac,mobile,ticket)
                       for r in db.execute("SELECT * FROM console_devices"))
        assert db.execute("SELECT count(*) FROM console_devices").fetchone()[0] == 2
    assert auth.connected(ticket)
    auth.detach(ticket)
    assert not auth.valid(mac, "mac")
    assert auth.valid(mobile, "phone")
    rig.now[0] += IDLE_TTL*1000
    assert not auth.valid(mobile, "phone")


def test_limited_management_ticket_cannot_become_an_owner_or_outlive_its_binding(rig):
    auth = login(rig)
    limited = auth.group_ticket(ROOM, ALICE, {"observe", "history", "voice"})
    token = auth.redeem(limited, "mac")
    assert auth.valid(token, "mac")
    with rig.app.store.read() as db:
        admin = auth.authority(db, token, "mac")
        assert not admin.owner and not admin.permits("elsewhere", "observe")
        assert admin.permits(ROOM.key, "voice") and admin.permits(ROOM.key, "history")
        assert all(not admin.permits(ROOM.key, r) for r in ["devices", "grants", "scope", "settings"])
    rig.app.grant(ROOM, ALICE, set())
    assert not auth.valid(token, "mac")
    with rig.app.store.read() as db, pytest.raises(Rejected):
        auth.authority(db, token, "mac")
    rig.app.grant(ROOM, ALICE, {"history.read"})
    assert not auth.valid(token, "mac")
    for actor, rights in [(ALICE, {"devices"}), ("absent", {"observe"}), (ALICE, {"grants"}), (ALICE, set())]:
        with pytest.raises(Rejected):
            auth.group_ticket(ROOM, actor, rights)


def test_ticket_issued_before_revocation_cannot_login_after_it(rig):
    auth = login(rig)
    ticket = auth.group_ticket(ROOM, ALICE, {"observe"})
    rig.app.grant(ROOM, ALICE, {"history.read"})
    token = auth.redeem(ticket, "mac")
    assert not token and not auth.connected(ticket)
    with rig.app.store.write() as db:
        assert db.execute("PRAGMA foreign_key_check").fetchone() is None


def test_revoke_session_invalidates_a_request_after_its_entrypoint_check(rig):
    auth = login(rig)
    mac, mobile = owner(auth), phone(auth)
    assert auth.valid(mobile, "phone")
    with rig.app.store.write() as db:
        first = auth.authority(db, mac, "mac")
        second = auth.authority(db, mobile, "phone")
        devices = auth.devices(db, first)
        assert {r["id"] for r in devices} == {first.device, second.device}
        assert all(v not in str(devices) for v in [mac, mobile, "test-only"])
        with pytest.raises(Rejected):
            auth.revoke_device(db, first, first.device)
        auth.revoke_device(db, first, second.device)
    assert not auth.valid(mobile, "phone") and auth.valid(mac, "mac")
    with rig.app.store.read() as db, pytest.raises(Rejected):
        auth.authority(db, mobile, "phone")
    assert not auth.valid(mac, "adapter")


def test_disabled_room_does_not_restore_delegation_on_reenable(rig):
    auth = login(rig)
    scoped = auth.redeem(auth.group_ticket(ROOM, ALICE, {"observe"}), "mac")
    rig.app.configure(ROOM, enabled=False)
    assert not auth.valid(scoped, "mac")
    rig.app.configure(ROOM, enabled=True)
    assert not auth.valid(scoped, "mac")
