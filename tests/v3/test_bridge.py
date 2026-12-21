"""Exercise the actual HTTP gateway and device journal using synthetic WeChat objects."""
import sys
from contextlib import contextmanager
from pathlib import Path
from threading import Event

import httpx
import pytest

from adapters.windows_wechat.v3.bridge import Bridge, client_for
from adapters.windows_wechat.v3.desktop import Desktop
from adapters.windows_wechat.v3.messages import source_key
from adapters.windows_wechat.v3.native import exclusive
from evals.v3.desktop_fixture import ROOM, Chat, Window, row
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.delivery.device import Device

from .http_support import running_gateway
from .support import ALICE, MONTH, bind


@contextmanager
def scenario(rig, tmp_path, *, send=True):
    app = rig.app
    app.configure(ROOM, enabled=True)
    app.grant(ROOM, ALICE, {"schedule.repeat", "history.read"})
    chat = Chat()
    window = Window(chat)
    chat.rows.append(row("@助手 上线前的旧指令", sort_seq=1, server_id=5))
    desktop = Desktop(chat, window, ROOM, chat.name, active=lambda _: window.active,
                      gate=lambda: None, settle=lambda: None, timeout=0)
    with (
        running_gateway(app, register=False, scope=ROOM) as http,
        Device(tmp_path / "desk", http, ROOM, "desk") as device,
    ):
        bridge = Bridge(device, chat, desktop if send else None)
        assert bridge.tick()["uploaded"] == 0
        chat.rows.append(
            row(
                "@助手 每个月4号提醒发月报",
                sort_seq=2,
                server_id=60,
                local_id=101,
                create_time=rig.now[0] // 1000,
            )
        )
        yield bridge, window, chat


def test_native_message_to_agent_to_verified_reply_and_no_echo(rig, tmp_path):
    with scenario(rig, tmp_path) as (bridge, window, _chat):
        assert bridge.tick()["uploaded"] == 1
        bind(rig.app, ROOM, ALICE, source_key("60"), MONTH)
        run = rig.app.work_one()
        window.edit = "已有草稿"
        assert bridge.tick()["desktop"] == "draft"
        assert window.count == 0 and window.edit == "已有草稿"
        assert rig.app.device_status(ROOM, "desk")["desktop"] == "draft"
        window.edit = ""
        assert bridge.tick()["delivery"] == "confirmed"
        assert rig.app.status(ROOM, ALICE, run)["delivery"] == ["confirmed"]
        assert window.count == 1 and len(rig.app.jobs(ROOM, ALICE)) == 1
        assert bridge.tick()["uploaded"] == 0 and rig.app.work_one() is None
        bridge.close()
        assert not rig.app.device_status(ROOM, "desk")["fresh"]


def test_receive_only_and_wrong_account_are_independent_of_connectivity(rig, tmp_path):
    with scenario(rig, tmp_path, send=False) as (bridge, window, chat):
        chat.account = "changed"
        assert bridge.tick()["read"] == "wrong_account"
        state = rig.app.device_status(ROOM, "desk")
        assert state["fresh"] and not state["receiving"]
        chat.account = ROOM.account
        assert bridge.tick()["uploaded"] == 1
        bind(rig.app, ROOM, ALICE, source_key("60"), MONTH)
        run = rig.app.work_one()
        assert bridge.tick()["desktop"] == "receive_only"
        assert rig.app.status(ROOM, ALICE, run)["delivery"] == ["pending"] and window.count == 0


def test_temporary_network_error_keeps_the_inbound_cursor_and_upload(rig, tmp_path):
    with scenario(rig, tmp_path) as (bridge, window, _chat):
        real = bridge.device.post

        def fail(path, body):
            raise httpx.ReadTimeout("fixture")

        bridge.device.post = fail
        with pytest.raises(httpx.ReadTimeout):
            bridge.tick()
        assert bridge.device.counters()["pending"] == 1 and not window.count
        bridge.device.post = real
        assert bridge.tick()["uploaded"] == 1
        assert bridge.tick()["uploaded"] == 0
        assert not bridge.device.counters()["pending"]


def test_background_retries_are_bounded_and_do_not_log_chat_text(rig, tmp_path):
    with scenario(rig, tmp_path) as (bridge, _window, _chat):
        states, delays = [], []

        def fail():
            raise httpx.ReadError("private contact details")

        class Stop(Event):
            def wait(self, timeout):
                delays.append(timeout)
                if len(delays) >= 12:
                    self.set()
                return self.is_set()

        bridge.tick = fail
        bridge.run(Stop(), notify=states.append)
        assert max(delays) <= 30 and delays[-1] > delays[0]
        assert states and len(states) < 12 and "private" not in str(states)


@pytest.mark.parametrize("url", ["http://example.org:99", "http://127.0.0.1@elsewhere:555",
                                 "http://127.0.0.1:8000?key=1", "file:///tmp", "https://test.com/path",
                                 "https://user:secret@localhost", "http://127.0.0.1#fragment"])
def test_transport_refuses_ambiguous_or_remote_plaintext_endpoints(url):
    with pytest.raises(ValueError):
        client_for(url, "x" * 40)


def test_transport_fixes_paths_auth_and_disables_redirects():
    with client_for("http://127.0.0.1:12345", "x" * 40) as http:
        assert str(http.base_url) == "http://127.0.0.1:12345/v3/"
        assert not http.trust_env and not http.follow_redirects
        assert http.headers["Authorization"] == "Bearer " + "x" * 40
    with pytest.raises(ValueError):
        client_for("https://example.org", "short")


def test_entrypoint_requires_explicit_mode_for_storage_or_network(monkeypatch, tmp_path, capsys):
    from adapters.windows_wechat.v3 import __main__ as cli

    @contextmanager
    def connect(scope, title, *, want_ui):
        assert scope == ROOM and title == "样例" and want_ui
        yield Chat(), type("Check", (), {"state": lambda _: "ready"})()

    monkeypatch.setattr(cli, "connect", connect)
    monkeypatch.delenv("WECHAT_V3_ADAPTER_TOKEN", raising=False)
    args = ["--account", ROOM.account, "--peer", ROOM.peer, "--title", "样例", "--data", str(tmp_path)]
    cli.main(args)
    assert not list(tmp_path.iterdir()) and "ready" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.main(args + ["--mode", "duplex"])
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 kernel mutex")
def test_native_mutex_excludes_a_second_adapter_and_releases_on_exit(tmp_path):
    name = "Local\\test_" + Path(tmp_path).name
    with exclusive(name), pytest.raises(Rejected, match="adapter_active"), exclusive(name):
        pytest.fail("second adapter")
    with exclusive(name):
        pass
