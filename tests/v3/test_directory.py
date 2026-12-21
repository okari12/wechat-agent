"""C02/C03. An account catalog is explicit, bound, and only visible to the operator."""

import secrets
from contextlib import contextmanager
from threading import Event, Thread
from types import SimpleNamespace

import httpx
import pytest

from adapters.windows_wechat.v3.bridge import Bridge
from evals.v3.desktop_fixture import ROOM, Chat, row
from wechat_agent.v3.app import Application
from wechat_agent.v3.console.panel import Panel, Stale
from wechat_agent.v3.contracts import Rejected, Scope, digest
from wechat_agent.v3.delivery import directory
from wechat_agent.v3.delivery.device import Device
from wechat_agent.v3.delivery.gateway import LocalGateway
from wechat_agent.v3.policy import access
from wechat_agent.v3.service import workers

from .http_support import event, running_gateway
from .support import ALICE, Model
from .test_operator_access import login, owner
from .test_operator_commands import Client

SECOND = Scope(ROOM.account, "group", "other@chatroom")
GROUPS = [{"peer": g.peer, "name": "同一群名"} for g in (ROOM, SECOND)]


@pytest.fixture
def catalog(tmp_path):
    time = [1797580800000]
    model = Model()
    with_app = Application(tmp_path / "service", provider=model, merge_ms=0, clock=lambda: time[0])
    try:
        directory.bind(with_app.store, ROOM.account, "desk")
        rig = SimpleNamespace(app=with_app, now=time, model=model)
        rig.auth = login(rig)
        rig.panel = Panel(with_app, rig.auth)
        rig.mac = Client(rig.panel, owner(rig.auth))
        rig.sync = lambda groups=GROUPS, instance="1" * 32: directory.sync(
            rig.app, ROOM.account, "desk", {"protocol": 3, "instance": instance, "groups": groups}
        )
        yield rig
    finally:
        with_app.close()


def toggle(rig, group, enabled, key="change", revision=None):
    return rig.mac.patch(key, revision or rig.mac.show(group)["revision"], "scope", {"enabled": enabled}, group)


def test_directory_only_owner_sees_stable_ids_and_new_groups_have_no_grants(catalog):
    r = catalog
    assert r.sync()["enabled"] == []
    listing = r.mac.request("GET", "/v3/scopes")["data"]["scopes"]
    assert {g["id"] for g in listing} == {ROOM.key, SECOND.key}
    assert all(not g["enabled"] and g["name"] == "同一群名" and g["available"] for g in listing)
    with pytest.raises(Rejected):
        r.mac.request("GET", "/v3/scopes/同一群名")
    snap = r.mac.show(SECOND)
    assert snap["data"]["account"] == ROOM.account
    assert r.sync(list(reversed(GROUPS)))["enabled"] == []
    toggle(r, SECOND, True, revision=snap["revision"])
    enrolled = r.sync()["enabled"]
    assert [g["peer"] for g in enrolled] == [SECOND.peer]
    assert r.sync()["enabled"] == enrolled
    with r.app.store.read() as db:
        assert not db.execute("SELECT * FROM grants").fetchall()
        assert not db.execute("SELECT * FROM members").fetchall()
        assert not db.execute("SELECT * FROM events").fetchall()
        assert not db.execute("SELECT * FROM jobs").fetchall()
    r.app.grant(SECOND, ALICE, {"history.read"})
    delegate = Client(r.panel, r.auth.redeem(r.auth.group_ticket(SECOND, ALICE, {"history"}), "mac"))
    assert delegate.request("GET", "/v3/scopes")["data"]["scopes"] == [
        {"id": SECOND.key, "peer": SECOND.peer, "kind": "group", "enabled": True}
    ]
    with pytest.raises(Rejected):
        delegate.show(ROOM)
    with pytest.raises(Rejected):
        delegate.patch("x", r.mac.show(ROOM)["revision"], "scope", {"enabled": True}, ROOM)
    toggle(r, SECOND, False, "off")
    assert r.sync()["enabled"] == []
    toggle(r, SECOND, True, "again")
    assert r.sync()["enabled"][0]["generation"] != enrolled[0]["generation"]


def test_rename_missing_expired_and_busy_catalog_are_not_activation_proof(catalog):
    r = catalog
    r.sync()
    initial = r.mac.show(ROOM)["revision"]
    r.sync([dict(GROUPS[0], name="新名")])
    r.sync([GROUPS[0]])
    with pytest.raises(Stale):
        toggle(r, ROOM, True, revision=initial)
    assert not r.mac.show(SECOND)["data"]["available"]
    with pytest.raises(Rejected, match="group_unavailable"):
        toggle(r, SECOND, True)
    with pytest.raises(Rejected, match="device_busy"):
        r.sync(instance="2" * 32)
    r.now[0] += 31_000
    assert not r.mac.show(ROOM)["data"]["available"]
    with pytest.raises(Rejected, match="group_unavailable"):
        toggle(r, ROOM, True)
    r.sync(instance="2" * 32)
    toggle(r, ROOM, True)
    r.now[0] += 31_000
    toggle(r, ROOM, False, "stop")


def test_catalog_rejects_unbound_accounts_invalid_snapshot_and_non_group_ids_atomically(catalog, rig):
    r = catalog
    for args in (("another", "desk"), (ROOM.account, "another")):
        with pytest.raises(Rejected):
            directory.bind(r.app.store, *args)
        with pytest.raises(Rejected):
            directory.sync(r.app, *args, {"protocol": 3, "instance": "1" * 32, "groups": GROUPS})
    with pytest.raises(Rejected):
        access.bind_local(r.app.store, ROOM, ALICE)
    with pytest.raises(Rejected):
        directory.bind(rig.app.store, ROOM.account, "desk")
    directory.bind(r.app.store, ROOM.account, "desk")
    for group in (
        {"peer": "alice", "name": "群"},
        dict(GROUPS[0], members=[ALICE]),
        dict(GROUPS[0], name="\n"),
        dict(GROUPS[0], name=False),
        GROUPS[0],
        dict(GROUPS[0], peer="x @chatroom"),
        dict(GROUPS[0], peer="@chatroom"),
    ):
        with pytest.raises(Rejected):
            r.sync([GROUPS[0], group])
    assert r.mac.request("GET", "/v3/scopes")["data"]["scopes"] == []


@contextmanager
def account_server(r):
    token = secrets.token_urlsafe(32)
    with LocalGateway(r.app, None, "desk", token, port=0, account=ROOM.account) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            with httpx.Client(
                base_url=f"http://127.0.0.1:{server.server_port}/v3/",
                trust_env=False,
                headers={"Authorization": "Bearer " + token},
                timeout=3,
            ) as client:
                yield client
        finally:
            server.shutdown()
            thread.join(timeout=3)
            assert not thread.is_alive()


def hello(device):
    return device.heartbeat(read="ok", desktop="receive_only", rejected=0)


def test_single_group_credentials_cannot_enumerate_or_route_to_account(rig):
    with running_gateway(rig.app) as client:
        assert client.post("groups", json={"groups": GROUPS}).status_code == 404
        assert (
            client.post(
                "groups", headers={"X-V3-Binding": digest("directory", ROOM.account, "desk")}, json={}
            ).status_code
            == 409
        )


def test_http_catalog_binds_account_and_revokes_old_generation(catalog, tmp_path):
    r = catalog
    with account_server(r) as http:

        def sync(bound=ROOM.account, **kw):
            return http.post(
                "groups",
                headers={"X-V3-Binding": digest("directory", bound, "desk")},
                json=dict(protocol=3, instance="1" * 32, **kw),
            )

        assert sync("forged", groups=GROUPS).status_code == 409
        assert sync(groups=GROUPS, account="x").status_code == 400
        assert sync().status_code == 409
        assert sync(groups=GROUPS).json() == {"enabled": []}
        toggle(r, ROOM, True)
        gen = sync().json()["enabled"][0]["generation"]
        with Device(tmp_path / "dev", http, ROOM, "desk") as d:
            d.instance = "1" * 32
            with pytest.raises(httpx.HTTPStatusError):
                hello(d)
            d.generation = gen
            hello(d)
            assert http.post(
                "events", headers={**d.headers(), "X-V3-Binding": digest(SECOND.key, "desk")}, json=event(r)
            ).status_code in (403, 409)
            toggle(r, ROOM, False, "stop")
            toggle(r, ROOM, True, "start")
            with pytest.raises(httpx.HTTPStatusError):
                hello(d)
            with pytest.raises(httpx.HTTPStatusError):
                d.post("events", event(r))
            d.generation = sync().json()["enabled"][0]["generation"]
            hello(d)
            d.post("events", event(r))
            assert sync(groups=GROUPS[1:]).json() == {"enabled": []}
            with pytest.raises(httpx.HTTPStatusError):
                d.post("events", dict(event(r), key="missing"))
            r.now[0] += 31_000
            assert sync().status_code == 409
        with r.app.store.read() as db:
            assert [tuple(row) for row in db.execute("SELECT s,key FROM events")] == [(ROOM.key, "msg")]


def test_reopen_seals_unuploaded_messages_and_first_page_as_history(catalog, tmp_path):
    r = catalog
    r.sync()
    toggle(r, ROOM, True)
    chat = Chat()

    def add(i):
        chat.rows.append(
            row("@助手 消息" + str(i), sort_seq=i, server_id=900 + i, local_id=i, create_time=r.now[0] // 1000)
        )

    def open_room(http):
        d = Device(tmp_path / "desk", http, ROOM, "desk")
        d.instance = "1" * 32
        d.generation = r.sync()["enabled"][0]["generation"]
        return d

    add(1)
    with account_server(r) as http:
        with open_room(http) as d:
            bridge = Bridge(d, chat)
            assert bridge.tick()["uploaded"] == 1
            assert r.app.work_one() is None
            add(2)
            assert bridge.inbox.scan() == 1
            assert d.counters()["pending"] == 1
            toggle(r, ROOM, False, "off")
            add(3)
            toggle(r, ROOM, True, "on")
            with pytest.raises(httpx.HTTPStatusError):
                d.upload()
            bridge.close()
        with open_room(http) as d:
            bridge = Bridge(d, chat)
            assert bridge.tick()["uploaded"] == 2
            assert r.app.work_one() is None
            add(4)
            assert bridge.inbox.scan() == 1
            bridge.close()
        with open_room(http) as d:
            bridge = Bridge(d, chat)
            assert bridge.tick()["uploaded"] == 1
            assert bridge.tick()["uploaded"] == 0
            bridge.close()
        with r.app.store.read() as db:
            assert [tuple(a) for a in db.execute("SELECT body,origin FROM events ORDER BY seq")] == [
                ("消息1", "history"),
                ("消息2", "history"),
                ("消息3", "history"),
                ("消息4", "live"),
            ]
            assert db.execute("SELECT count(*) FROM runs").fetchone()[0] == 1


def test_service_recovers_timers_and_indexes_only_when_requested(catalog, monkeypatch):
    r = catalog
    r.sync()
    toggle(r, ROOM, True)
    toggle(r, SECOND, True, "another")
    with r.app.store.write() as db:
        db.execute("INSERT INTO media_policy VALUES(?,1,'all',1)", (SECOND.key,))
    done, timer = Event(), Event()
    checked = []
    times = set()

    def index(group, *, batch):
        checked.append(group)
        done.set()
        return {"state": "done", "processed": 0}

    def recover(db, s, now):
        times.add(s)
        if len(times) >= 2:
            timer.set()

    monkeypatch.setattr(r.app.media, "reindex", index)
    monkeypatch.setattr(r.app.delivery, "recover", recover)
    with workers(r.app, None, interval=0.02):
        assert timer.wait(1)
        assert done.wait(1)
    assert checked == [SECOND] and times == {ROOM.key, SECOND.key}


def test_new_account_lease_retires_recent_device_heartbeat(catalog, tmp_path):
    r = catalog
    r.sync()
    toggle(r, ROOM, True)
    with account_server(r) as http, Device(tmp_path / "dev", http, ROOM, "desk") as d:
        d.instance = "1" * 32
        d.generation = r.sync()["enabled"][0]["generation"]
        r.now[0] += 20_000
        hello(d)
        r.now[0] += 11_000
        r.sync(instance="2" * 32)
        with pytest.raises(httpx.HTTPStatusError):
            d.post("events", event(r))
        d.instance = "2" * 32
        hello(d)
        d.post("events", event(r))
