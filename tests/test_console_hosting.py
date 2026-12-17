import json
import os
import socket
from contextlib import closing
import httpx
import pytest

from console_fixtures import panel


def test_console_disabled_by_default_does_not_create_private_storage(panel):
    from wechat_agent.console.hosting import start
    home = panel.rt.config.data_dir / ".console"
    server = start(panel.rt)
    try:
        assert not server.listeners
        assert not home.exists()
    finally:
        server.close()


def configured(panel, info):
    home = panel.rt.config.data_dir / ".console"
    home.mkdir(mode=0o700)
    file = home / "listen.json"
    file.write_text(json.dumps(info))
    file.chmod(0o600)
    return home


def free_port():
    with closing(socket.socket()) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_reuses_existing_runtime_does_not_start_scheduler_or_own_gateway(panel, monkeypatch):
    from wechat_agent.console.hosting import start, issue
    from wechat_agent.gateway import http_server
    rt = panel.rt
    port = free_port()
    configured(panel, {"port":port})
    def fail(*a, **kw):
        raise AssertionError("duplicate worker")
    monkeypatch.setattr(http_server, "build_runtime", fail)
    monkeypatch.setattr(http_server, "make_http_server", fail)
    monkeypatch.setattr(rt.scheduler, "start", fail)
    server = start(rt)
    try:
        assert len(server.listeners) == 1
        url = f"http://127.0.0.1:{port}"
        with httpx.Client(base_url=url, trust_env=False, headers={"Origin":url}) as client:
            page = client.get("/")
            assert 'data-online="mac"' in page.text
            ticket = issue(rt.config)
            session = client.post("/api/login", json={"ticket":ticket}).json()["token"]
            client.headers["Authorization"] = "Bearer " + session
            assert client.post("/api/load", json={}).json()["online"]
            before = client.post("/api/room", json=dict(scope="group:a@chatroom")).json()
            changed = client.post("/api/room", json=dict(scope=before["scope"], revision=before["revision"],
                                   changes={"enabled":False})).json()
            assert not changed["enabled"] and not rt.is_group_enabled("a@chatroom")
            assert client.post("/api/stop", json={}).status_code == 400
            assert client.post("/api/exit", json={}).status_code == 200
            assert client.post("/api/load", json={}).status_code == 403
            assert client.get("/").status_code == 200
    finally:
        server.close()
    assert not server.listeners
    assert not rt.is_group_enabled("a@chatroom")
    with pytest.raises(httpx.ConnectError):
        httpx.get(url, timeout=1, trust_env=False)


@pytest.mark.parametrize("info", [{"port":"8090"}, {"port":True}, {"port":-1}, {"port":0},
                                  {"port":8900, "host":"0.0.0.0"}, {"port":99999}, []])
def test_invalid_host_or_port_does_not_start_any_listener(panel, info):
    from wechat_agent.console.hosting import start
    configured(panel, info)
    service = start(panel.rt)
    try:
        assert not service.listeners
        assert panel.rt.is_group_enabled("a@chatroom")
    finally:
        service.close()


def test_failed_bind_and_broken_mobile_config_are_isolated_from_service(panel):
    from wechat_agent.console.hosting import start
    with closing(socket.socket()) as held:
        held.bind(("127.0.0.1", 0))
        held.listen()
        home = configured(panel, dict(port=held.getsockname()[1]))
        app = start(panel.rt)
        assert not app.listeners
        app.close()
    (home / "listen.json").write_text(json.dumps({"port":free_port(), "mobile":{"bind":"0.0.0.0"}}))
    app = start(panel.rt)
    try:
        assert len(app.listeners) == 1
        assert app.listeners[0].server_address[0] == "127.0.0.1"
    finally:
        app.close()


def test_active_static_directory_follows_release_switch(tmp_path, panel):
    from wechat_agent.console.hosting import start
    assets = tmp_path / "active" / "scripts" / "console"
    assets.mkdir(parents=True)
    (assets / "app.js").write_text("first")
    port = free_port()
    configured(panel, dict(port=port, static=str(assets)))
    app = start(panel.rt)
    try:
        url = f"http://127.0.0.1:{port}/app.js"
        assert httpx.get(url, trust_env=False).text == "first"
        (assets / "app.js").write_text("next")
        assert httpx.get(url, trust_env=False).text == "next"
        if os.name != "nt":
            (assets / "app.js").unlink()
            (assets / "app.js").symlink_to(tmp_path/"active")
            assert httpx.get(url, trust_env=False).status_code == 404
    finally:
        app.close()


def test_gateway_main_attaches_once_and_closes_only_its_own_console(panel,monkeypatch):
    from unittest.mock import Mock
    from wechat_agent.gateway import http_server as gateway
    from wechat_agent.console import hosting
    rt = panel.rt
    fake_server, handle = Mock(), Mock()
    start = Mock(return_value=handle)
    monkeypatch.setattr(hosting, "start", start)
    monkeypatch.setattr(gateway.AgentConfig, "from_env", lambda:rt.config)
    monkeypatch.setattr(gateway, "build_runtime", lambda cfg:rt)
    monkeypatch.setattr(gateway, "make_http_server", lambda runtime:fake_server)
    monkeypatch.setattr(gateway.signal, "signal", lambda *a:None)
    monkeypatch.setattr(rt.scheduler, "start", Mock())
    monkeypatch.setattr(rt, "replay_orphaned_tasks_async", lambda **kw:0)
    monkeypatch.setattr(rt, "drain", Mock(return_value=True))
    monkeypatch.setattr(rt.db, "close", Mock())
    gateway.main()
    start.assert_called_once_with(rt)
    handle.close.assert_called_once_with()
    rt.scheduler.start.assert_called_once_with()
    fake_server.serve_forever.assert_called_once_with()
