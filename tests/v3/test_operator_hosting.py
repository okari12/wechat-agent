"""V3 uses the existing private management host and Mac connection helper."""
from contextlib import closing
import json
import socket

import httpx
import pytest

from scripts import mac_console as launcher

from .support import ROOM


def test_console_opt_in_shares_runtime_and_attach_revoke_without_a_second_worker(rig):
    from wechat_agent.v3.console import start
    from wechat_agent.v3.console.__main__ import session
    app = rig.app
    home = app.store.root / ".console"
    with closing(start(app)) as host:
        assert not host.listeners and not home.exists()
    home.mkdir(mode=0o700)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        port = sock.getsockname()[1]
    path = home/"listen.json"
    path.write_text(json.dumps(dict(port=port)))
    path.chmod(0o600)
    with closing(start(app)) as host:
        assert len(host.listeners) == 1
        origin = f"http://127.0.0.1:{port}"
        with session(app.store.root) as auth, httpx.Client(base_url=origin, trust_env=False,
                                                         headers={"Origin":origin}) as c:
            ticket = auth.ticket()
            token = c.post("/api/login",json=dict(ticket=ticket)).json()["token"]
            c.headers["Authorization"] = "Bearer "+token
            assert auth.connected(ticket)
            assert c.get("/v3/scopes").json()["data"]["scopes"][0]["id"] == ROOM.key
            auth.detach(ticket)
            assert c.get("/v3/scopes").status_code == 403
    assert not rig.model.calls and not (home/"access.sqlite3").exists()
    assert app.jobs(ROOM,"alice") == []


def test_no_cli_bootstrap_of_untrusted_missing_database(tmp_path):
    from wechat_agent.v3.console.__main__ import session
    with pytest.raises(ValueError):
        with session(tmp_path):
            pytest.fail("accepted a missing service")
    assert not (tmp_path/"v3.sqlite3").exists()


def test_mac_launch_can_target_only_the_configured_v3_store_without_interpolating_a_shell(tmp_path):
    cfg = dict(port=8791, target="agent.example", jump="", v3_data="/var/lib/agent-v3")
    path = tmp_path/"config.json"
    path.write_text(json.dumps(cfg))
    path.chmod(0o600)
    assert launcher.settings(path) == cfg
    for action in ("pair", "attach"):
        command = launcher.ssh(cfg, action)
        assert command[-1].endswith(f"-m wechat_agent.v3.console {action} --data /var/lib/agent-v3")
    for value in ("", True, "/", "/a/../b", "/a b", "/a;exit", "--test", "$PWD", "/home/$(echo)"):
        path.write_text(json.dumps(dict(cfg, v3_data=value)))
        with pytest.raises(ValueError):
            launcher.settings(path)
