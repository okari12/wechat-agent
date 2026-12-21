"""Account adapter with two same-named rooms, a single foreground and the actual HTTP protocol."""

import json
import sys
from contextlib import nullcontext
from types import SimpleNamespace

import httpx
import pytest

from adapters.windows_wechat.v3.desktop import Desktop
from adapters.windows_wechat.v3.groups import Groups
from evals.v3.desktop_fixture import ROOM, Chat, Window, row
from wechat_agent.v3.contracts import Rejected

from .test_conversation import chat as converse
from .test_directory import SECOND, account_server, toggle
from .test_directory import catalog as catalog  # noqa: PLC0414 - shared pytest fixture


class Rooms(Chat):
    def __init__(self):
        super().__init__()
        self.additional = [{"username": SECOND.peer, "name": self.name, "members": self.members}]
        self.other = []
        self.read = []

    def get_messages(self, peer, limit):
        self.read.append(peer)
        rows = self.rows if peer == ROOM.peer else self.other
        return sorted(rows, key=lambda r: r["sort_seq"], reverse=True)[:limit]


def test_names_never_select_a_group_and_only_enabled_rooms_are_read(catalog, tmp_path):
    r = catalog
    stamp = r.now[0] // 1000
    chat = Rooms()
    chat.additional[0]["members"].append({"username": "private", "nick_name": "秘密成员"})
    win = Window(chat)

    def desktop(scope, title):
        return Desktop(
            chat, win, scope, title, active=lambda _: True, gate=lambda: None, settle=lambda: None, timeout=0
        )

    observed = []
    with account_server(r) as http:
        http.event_hooks["request"].append(
            lambda request: observed.append(json.loads(request.content)) if request.url.path == "/v3/groups" else None
        )
        groups = Groups(tmp_path / "desk", http, ROOM.account, "desk", chat, desktop=desktop)
        try:
            assert groups.tick()["active"] == 0
            assert not chat.read and "秘密" not in str(observed)
            assert list(observed[0]["groups"][0]) == ["peer", "name"]
            assert set(observed[0]) == {"instance", "groups", "protocol"}
            toggle(r, ROOM, True)
            assert groups.tick()["active"] == 1
            assert set(chat.read) == {ROOM.peer}
            assert r.app.device_status(ROOM, "desk")["desktop"] == "ambiguous_title"
            toggle(r, SECOND, True, "two")
            assert groups.tick()["active"] == 2
            chat.rows.append(row("甲群消息", create_time=stamp))
            chat.other.append(row("乙群消息", create_time=stamp))
            assert groups.tick()["uploaded"] == 2
            with r.app.store.read() as db:
                assert dict(db.execute("SELECT s,body FROM events")) == {ROOM.key: "甲群消息", SECOND.key: "乙群消息"}
            toggle(r, SECOND, False, "stop")
            chat.read.clear()
            chat.additional[0]["name"] = "换了群名"
            assert groups.tick(refresh=True)["active"] == 1
            assert set(chat.read) == {ROOM.peer}
            assert r.app.device_status(ROOM, "desk")["ready"]
            assert r.mac.show(SECOND)["data"]["name"] == "换了群名"
            chat.account = "wrong"
            chat.read.clear()
            with pytest.raises(Rejected, match="wrong_account"):
                groups.tick(refresh=True)
            assert not chat.read and not win.count
            state = r.app.device_status(ROOM, "desk")
            assert not state["receiving"] and state["read"] == "wrong_account"
        finally:
            groups.close()


def test_cannot_mix_account_snapshot_if_login_changed_while_reading_groups(catalog, tmp_path):
    r = catalog
    chat = Rooms()
    before = chat.get_groups

    def switch():
        chat.account = "switched"
        return before()

    chat.get_groups = switch
    with account_server(r) as http:
        groups = Groups(tmp_path / "desk", http, ROOM.account, "desk", chat)
        try:
            with pytest.raises(Rejected, match="wrong_account"):
                groups.tick()
            assert r.mac.request("GET", "/v3/scopes")["data"]["scopes"] == []
        finally:
            groups.close()


def test_directory_mode_never_auto_grants_a_bootstrap_member(tmp_path, monkeypatch):
    from adapters.windows_wechat.v3 import __main__ as win
    from wechat_agent.v3 import __main__ as host

    monkeypatch.setenv("WECHAT_V3_ADAPTER_TOKEN", "a" * 40)
    args = ["--account", ROOM.account, "--device", "desk", "--data", str(tmp_path / "isolated")]
    entry = ["host", *args, "--model", "example", "--base-url", "https://model.example/"]
    enabled = ["--group-directory"]
    opened = []
    monkeypatch.setattr(host, "provider_for", lambda _: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(host, "workers", lambda *args: nullcontext())

    def inspect(server, **kw):
        assert server.account == ROOM.account and server.scope is None
        with server.app.store.read() as db:
            assert not db.execute("SELECT * FROM scopes").fetchall()
            assert not db.execute("SELECT * FROM grants").fetchall()
        opened.append("host")

    monkeypatch.setattr(host.LocalGateway, "serve_forever", inspect)
    for flags in (
        [],
        ["--member", "x"],
        [*enabled, "--member", "x"],
        [*enabled, "--peer", "x"],
        [*enabled, "--kind", "dm"],
        [*enabled, "--charts"],
        [*enabled, "--web", "--auto-share"],
    ):
        monkeypatch.setattr(sys, "argv", entry + flags)
        with pytest.raises(SystemExit):
            host.main()
    monkeypatch.setattr(sys, "argv", entry + enabled)
    host.main()
    monkeypatch.setattr(win, "connect", lambda *args, **kw: nullcontext((Rooms(), None)))
    monkeypatch.setattr(Groups, "run", lambda self, *args, **kw: opened.append(self.account))
    adapter = [*args, *enabled, "--endpoint", "http://127.0.0.1:3333"]
    for flags in ([], ["--mode", "receive", "--peer", ROOM.peer], ["--mode", "receive", "--title", "样例"]):
        with pytest.raises(SystemExit):
            win.main(adapter + flags)
    win.main(adapter + ["--mode", "receive"])
    assert opened == ["host", ROOM.account]


def test_acknowledge_already_sent_after_disable_and_restart_without_reopening(catalog, tmp_path, monkeypatch):
    r = catalog
    chat = Chat()
    win = Window(chat)

    def desktop(scope, title):
        return Desktop(
            chat, win, scope, title, active=lambda _: True, gate=lambda: None, settle=lambda: None, timeout=0
        )

    with account_server(r) as http:
        groups = Groups(tmp_path / "desk", http, ROOM.account, "desk", chat, desktop=desktop)
        try:
            groups.tick()
            toggle(r, ROOM, True)
            groups.tick()
            converse(r, "ask", "你好", scope=ROOM)
            d = groups.rooms[ROOM.peer].device
            monkeypatch.setattr(d, "_ack", lambda *args: (_ for _ in ()).throw(httpx.ReadTimeout("lost ack")))
            assert groups.tick()["errors"] == 1 and win.count == 1
            assert d.counters()["receipts"] == 1
            toggle(r, ROOM, False, "stop")
        finally:
            groups.close()
        chat.get_messages = lambda *a, **k: pytest.fail("disabled room opened")
        r.now[0] += 31_000
        groups = Groups(tmp_path / "desk", http, ROOM.account, "desk", chat, desktop=desktop)
        try:
            assert groups.tick()["active"] == 0
            assert win.count == 1
            with r.app.store.read() as db:
                assert db.execute("SELECT state FROM outbox").fetchone()[0] == "confirmed"
            groups.tick()
            assert win.count == 1
        finally:
            groups.close()


@pytest.mark.parametrize("mode", ["bundle", "legacy", "uncertain", "conflict", "unavailable"])
def test_closed_group_replays_the_same_receipt_without_resubmission(tmp_path, mode):
    from hashlib import sha256

    from wechat_agent.v3.delivery.device import Confirmation, Device, Payload

    sent = []

    def gateway(request):
        assert request.url.path == "/v3/outbox/receipt"
        sent.append((request.headers["X-V3-Binding"], json.loads(request.content)))
        if len(sent) == 1 or mode == "unavailable":
            raise httpx.ReadTimeout("lost receipt")
        state = "uncertain" if mode in ("uncertain", "conflict") else "confirmed"
        return httpx.Response(200, json={"state": state})

    with httpx.Client(transport=httpx.MockTransport(gateway), base_url="http://localhost/v3/") as client:
        groups = Groups(tmp_path, client, ROOM.account, "desk", Chat())
        with Device(tmp_path, client, ROOM, "desk") as device:
            db = device.db
            db.execute("CREATE TABLE wx_generation(b TEXT PRIMARY KEY, owner TEXT, generation TEXT)")
            db.execute("INSERT INTO wx_generation VALUES(?,?,?)", (device.binding, groups.headers["X-V3-Binding"], "gen"))
            db.execute("INSERT INTO submissions(b,item,attempt,result) VALUES(?,?,?,?)",
                       (device.binding, "item", "attempt", "uncertain"))
            originals = () if mode == "legacy" else (b"second", b"first")
            hashes = tuple(sha256(raw).hexdigest() for raw in originals)
            payload = Payload(ROOM, "item", "", b"", originals=originals)
            outcome = None if mode == "uncertain" else Confirmation("source", hashes)
            result = device._record(payload, "attempt", outcome)
            with pytest.raises(httpx.ReadTimeout):
                device.reconcile()
            if mode == "legacy":
                db.execute("DROP TABLE original_receipts")
            failed = mode in ("conflict", "unavailable")
            assert groups._closed_receipts() == int(failed)
            assert device.counters()["receipts"] == int(failed)
            expected = {"attempt": "attempt", "result": result}
            if result == "confirmed":
                expected["reply_item"] = "item"
            if hashes and result == "confirmed":
                expected["digests"] = list(hashes)
            assert sent == [(device.binding, expected)] * 2
