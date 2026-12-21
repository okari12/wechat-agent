"""Real directory gateway and device journal. Only WeChat and the model are synthetic."""

from contextlib import contextmanager, nullcontext
from threading import Event

import pytest

from adapters.windows_wechat.v3 import __main__ as cli
from adapters.windows_wechat.v3.desktop import Desktop
from adapters.windows_wechat.v3.groups import Groups
from evals.v3.desktop_fixture import ROOM, Window, row
from wechat_agent.v3.contracts import Rejected

from .test_conversation import chat as converse
from .test_directory import SECOND, account_server, toggle
from .test_directory import catalog as catalog  # noqa: PLC0414 - shared pytest fixture
from .test_group_bridge import Rooms
from .test_media import picture
from .test_wechat_file_handoff import native_card
from .test_wechat_media import photo


class SwitchWindow(Window):
    def __init__(self, chat):
        super().__init__(chat)
        self.opened, self.sent = [], []
        self.on_sent = self.record
        self.fault = ""
        self.settled = False

    def open_chat(self, title, *, section, retries):
        self.opened.append((title, section, retries))
        if self.fault == "exception":
            raise RuntimeError("UIA failure")
        if self.fault == "miss":
            return False
        self.name = title
        return True

    def settle(self):
        if not self.opened:
            return
        self.settled = True
        if self.fault == "mismatch":
            self.name += "同学会"
        elif self.fault == "changed":
            self.chat.account = "other-account"
        elif self.fault == "draft":
            self.edit = "群里的草稿"
        elif self.fault == "disabled":
            self.IsEnabled = False
        elif self.fault == "duplicate":
            self.chat.additional.append({"name": self.name, "username": "new@chatroom"})
        elif self.fault == "focus":
            self.active = False

    def record(self, message):
        peer, rows = ((SECOND.peer, self.chat.other) if self.name == "乙组" else (ROOM.peer, self.chat.rows))
        self.sent.append((peer, message["content"]))
        number = 2000 + self.count
        rows.append({**message, "local_id": number, "server_id": str(number), "sort_seq": number})


@contextmanager
def directory(rig, tmp_path, *, switch=True, export=None):
    chat = Rooms()
    chat.additional[0]["name"] = "乙组"
    win = SwitchWindow(chat)

    def desktop(scope, title):
        return Desktop(chat, win, scope, title, active=lambda _: win.active, gate=lambda: None,
                       settle=win.settle, timeout=0)

    with account_server(rig) as http:
        groups = Groups(tmp_path / "device", http, ROOM.account, "desk", chat,
                        desktop=desktop, auto_switch=switch, export=export)
        try:
            assert groups.tick()["active"] == 0
            toggle(rig, ROOM, True)
            toggle(rig, SECOND, True, "second")
            assert groups.tick()["active"] == 2 and not win.opened
            yield groups, win
        finally:
            groups.close()


def outbox(rig, scope=SECOND):
    with rig.app.store.read() as db:
        return [tuple(r) for r in db.execute("SELECT state, attempts FROM outbox WHERE s=? ORDER BY rowid",
                                            (scope.key,))]


def test_cli_requires_explicit_duplex_directory(monkeypatch, tmp_path):
    monkeypatch.setenv("WECHAT_V3_ADAPTER_TOKEN", "a" * 40)
    monkeypatch.setattr(cli, "connect", lambda *_a, **_k: nullcontext((Rooms(), None)))
    enabled = []
    monkeypatch.setattr(Groups, "run", lambda self, *_a, **_k: enabled.append(self.auto_switch))
    args = ["--account", ROOM.account, "--device", "desk", "--data", str(tmp_path),
            "--endpoint", "http://127.0.0.1:3333"]
    for flags in (["--group-directory", "--mode", "receive"], ["--group-directory"],
                  ["--peer", ROOM.peer, "--title", "甲组", "--mode", "duplex"]):
        with pytest.raises(SystemExit):
            cli.main([*args, *flags, "--auto-switch"])
    with pytest.raises(Rejected, match="duplex_required"):
        Groups(tmp_path, None, ROOM.account, "desk", Rooms(), auto_switch=True)
    duplex = [*args, "--group-directory", "--mode", "duplex"]
    with pytest.raises(SystemExit):
        cli.main([*duplex, "--auto"])
    cli.main(duplex)
    cli.main([*duplex, "--auto-switch"])
    assert enabled == [False, True]


def test_default_never_opens_even_with_pending_delivery(catalog, tmp_path):
    with directory(catalog, tmp_path, switch=False) as (groups, win):
        converse(catalog, "ask", "你好", scope=SECOND)
        groups.tick()
        assert not win.opened and not win.sent and outbox(catalog) == [("pending", 0)]


def test_switch_before_claim_then_confirm_once(catalog, tmp_path):
    with directory(catalog, tmp_path) as (groups, win):
        converse(catalog, "ask", "你好", "乙组回复", scope=SECOND)
        claims = []

        def observe(request):
            if request.url.path == "/v3/outbox/claim":
                claims.append((win.name, win.settled, win.edit, request.headers["X-V3-Binding"]))

        groups.http.event_hooks["request"].append(observe)
        assert groups.tick()["desktop"] == "ready"
        assert catalog.app.device_status(SECOND, "desk")["ready"]
        assert not catalog.app.device_status(ROOM, "desk")["ready"]
        groups.tick()
        assert claims == [("乙组", True, "", groups.rooms[SECOND.peer].device.binding)]
        assert win.opened == [("乙组", "群聊", 1)] and win.sent == [(SECOND.peer, "乙组回复")]
        assert outbox(catalog) == [("confirmed", 1)]


@pytest.mark.parametrize("action", ["cancel", "disable"])
def test_recheck_after_directory_hint_before_navigation(catalog, tmp_path, action):
    with directory(catalog, tmp_path) as (groups, win):
        converse(catalog, "ask", "你好", scope=SECOND)
        observed = []

        def change(response):
            if response.request.url.path == "/v3/groups":
                response.read()
                observed.extend(r["peer"] for r in response.json()["enabled"] if r["pending"])
                if action == "cancel":
                    catalog.app.exclude(SECOND, "ask")
                else:
                    toggle(catalog, SECOND, False, "stop")

        groups.http.event_hooks["response"].append(change)
        groups.tick()
        assert observed == [SECOND.peer] and not win.opened and not win.sent
        assert not any(n for _, n in outbox(catalog))


@pytest.mark.parametrize(("problem", "state"), [
    ("duplicate", "ambiguous_title"), ("edit", "draft"), ("unknown", "input_unavailable"),
    ("empty_title", "wrong_window"), ("minimized", "unfocused"), ("renamed", "wrong_target"),
])
def test_never_leave_an_unverified_or_occupied_chat(catalog, tmp_path, problem, state):
    with directory(catalog, tmp_path) as (groups, win):
        converse(catalog, "ask", "你好", scope=SECOND)
        if problem == "duplicate":
            win.chat.additional.append({"username": "disabled@chatroom", "name": "乙组"})
        elif problem == "renamed":
            win.chat.additional[0]["name"] = "已改名"
        elif problem == "minimized":
            win.active = False
        elif problem == "empty_title":
            win.name = ""
        else:
            win.edit = "  " if problem == "edit" else None
        before = win.edit
        assert groups.tick()["desktop"] == state
        assert not win.opened and not win.sent and win.edit == before
        assert outbox(catalog) == [("pending", 0)]


@pytest.mark.parametrize(("fault", "state"), [
    ("mismatch", "wrong_window"), ("changed", "wrong_account"), ("draft", "draft"),
    ("disabled", "input_unavailable"), ("duplicate", "ambiguous_title"), ("focus", "unfocused"),
    ("miss", "switch_failed"), ("exception", "desktop_unavailable"),
])
def test_settle_and_revalidate_before_any_lease(catalog, tmp_path, fault, state):
    with directory(catalog, tmp_path) as (groups, win):
        converse(catalog, "ask", "你好", scope=SECOND)
        win.fault = fault
        assert groups.tick()["desktop"] == state
        assert catalog.app.device_status(SECOND, "desk")["desktop"] == state
        assert len(win.opened) == 1 and not win.sent and outbox(catalog) == [("pending", 0)]
        if fault == "draft":
            assert win.edit == "群里的草稿"
        if fault == "changed":
            assert not catalog.app.device_status(SECOND, "desk")["receiving"]


def test_round_robin_even_if_both_rooms_keep_work(catalog, tmp_path):
    with directory(catalog, tmp_path) as (groups, win):
        for i in range(3):
            for scope in (ROOM, SECOND):
                converse(catalog, f"ask{i}", "你好", f"回复{i}", scope=scope)
        for turn in range(6):
            groups.tick()
            assert len(win.sent) == turn + 1
        assert [s for s, _ in win.sent] == [SECOND.peer, ROOM.peer] * 3
        for scope in (ROOM, SECOND):
            assert outbox(catalog, scope) == [("confirmed", 1)] * 3


def test_failed_switch_yields_and_inbound_continues(catalog, tmp_path):
    with directory(catalog, tmp_path) as (groups, win):
        for scope in (SECOND, ROOM):
            converse(catalog, "ask", "你好", scope=scope)
        win.fault = "exception"
        assert groups.tick()["desktop"] == "desktop_unavailable"
        win.chat.other.append(row("乙组新消息", create_time=catalog.now[0] // 1000))
        assert groups.tick()["uploaded"] == 1
        assert win.sent == [(ROOM.peer, "可以")] and outbox(catalog) == [("pending", 0)]
        with catalog.app.store.read() as db:
            assert db.execute("SELECT s FROM events WHERE body='乙组新消息'").fetchone()[0] == SECOND.key


@pytest.mark.parametrize("case", ["future", "expired", "disabled", "excluded", "recording"])
def test_no_ui_turn_without_live_work(catalog, tmp_path, case):
    with directory(catalog, tmp_path) as (groups, win):
        converse(catalog, "ask", "你好", scope=SECOND)
        if case == "disabled":
            toggle(catalog, SECOND, False, "stop")
        elif case == "excluded":
            catalog.app.exclude(SECOND, "ask")
        elif case == "recording":
            (groups.root / "v3-recording-open").touch()
        elif case == "future":
            with catalog.app.store.write() as db:
                db.execute("UPDATE outbox SET ready=ready+10000")
        else:
            catalog.now[0] += 1_000_000
        groups.tick(refresh=True)
        assert not win.opened and not win.sent


@pytest.mark.parametrize("kind", ["image", "file"])
def test_only_current_preview_tickets_can_use_the_window(catalog, tmp_path, kind):
    payload = picture() if kind == "image" else b"small text file"
    started, release = Event(), Event()
    calls = []

    @contextmanager
    def exporter(device, stop):
        def save(key, parts):
            calls.append((device.scope, win.name, parts))
            started.set()
            release.wait(4)
            return {"1": payload}
        yield save

    exporter.needs_ui = True
    with directory(catalog, tmp_path, export=lambda _: exporter) as (groups, win):
        if kind == "image":
            catalog.app.set_media(SECOND, enabled=True)
            content, category = photo(payload), "图片"
        else:
            catalog.app.set_skill(SECOND, "files", enabled=True)
            catalog.app.grant(SECOND, "alice", {"files.read"})
            content, category = native_card(payload, "样本.txt"), "文件/链接/卡片"
        dev = groups.rooms[SECOND.peer].device
        queue = "media_uploads" if kind == "image" else "file_uploads"
        dev.db.execute(f"INSERT INTO {queue}(b,source,part) VALUES(?,?,'1')", (dev.binding, "expired"))
        groups.tick()
        assert not win.opened
        win.edit = "我的草稿"
        win.chat.other.append(row(content, type=category, create_time=catalog.now[0] // 1000))
        assert groups.tick()["desktop"] == "draft" and not win.opened
        assert dev.db.execute(f"SELECT attempts FROM {queue}").fetchone()[0] == 0
        win.edit = ""
        try:
            groups.tick()
            assert started.wait(2) and calls == [(SECOND, "乙组", ("1",))]
            converse(catalog, "other", "你好", scope=ROOM)
            assert groups.tick()["desktop"] == "reading_media"
            assert len(win.opened) == 1 and not win.sent
        finally:
            release.set()
        groups.rooms[SECOND.peer].media.finish(timeout=3)
        assert not dev.media_pending() and not dev.files_pending()
        groups.tick()
        assert win.sent == [(ROOM.peer, "可以")]
