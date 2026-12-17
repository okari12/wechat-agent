"""Exercise the control plane through real HTTP on loopback."""
from contextlib import contextmanager
import threading
from unittest.mock import Mock

import httpx
import pytest


@contextmanager
def running(tmp_path, phone=False):
    from wechat_agent.console.access import Access
    from wechat_agent.console.server import make_server
    access = Access(tmp_path / ".console")
    panel = Mock()
    panel.dispatch.return_value = {"ok": True}
    origin = "http://phone.invalid:8792" if phone else ""
    with make_server(panel, access, port=0, mobile_origin=origin) as server:
        assert server.server_address[0] == "127.0.0.1"
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        url = "http://127.0.0.1:%d" % server.server_port
        origin = origin or url
        try:
            with httpx.Client(base_url=url, trust_env=False, headers={
                "Origin": origin, "Host": origin.split("//")[1]
            }) as client:
                yield client, panel, access
        finally:
            server.shutdown()
            thread.join(1)


def test_mac_login_does_not_accept_gateway_credentials_or_leak_to_static_content(tmp_path):
    with running(tmp_path) as (client, panel, a):
        ticket = a.ticket()
        for path in ("/", "/app.js", "/style.css"):
            r = client.get(path)
            assert r.status_code == 200 and ticket not in r.text
            assert r.headers["cache-control"] == "no-store"
            assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
            assert "access-control-allow-origin" not in r.headers
        for path in ("/.env", "/app.js?secret", "/api/load", "/health", "/samples/private.wav"):
            assert client.get(path).status_code == 404
        assert client.post("/api/load", json={}, headers={"Authorization":"Bearer " + ticket}).status_code == 403
        assert client.post("/api/login", json={"ticket":ticket}, headers={"Origin":"http://attacker.invalid"}).status_code == 403
        assert client.post("/api/login", json={"ticket":ticket}, headers={"Host":"localhost"}).status_code == 403
        assert client.post("/api/login", json={"code":"123456"}).status_code == 403
        token = client.post("/api/login", json={"ticket":ticket}).json()["token"]
        assert token and token != ticket
        assert client.post("/api/login", json={"ticket":ticket}).status_code == 403
        client.headers["Authorization"] = "Bearer " + token
        assert client.post("/api/load", json={}).json() == {"ok": True}
        panel.dispatch.assert_called_once_with("load", {})
        assert client.post("/api/exit", json={}).status_code == 200
        assert client.post("/api/load", json={}).status_code == 403
        assert client.get("/").status_code == 200
        panel.dispatch.assert_called_once()


def test_private_phone_has_separate_sign_in_and_does_not_accept_ssh_tokens(tmp_path):
    from wechat_agent.console.access import mobile_code
    with running(tmp_path, True) as (client, panel, a):
        ticket = a.ticket()
        assert client.post("/api/login", json={"ticket":ticket}).status_code == 403
        token = a.redeem(ticket, "mac")
        assert client.post("/api/load", headers={"Authorization":"Bearer "+token}, json={}).status_code == 403
        key = a.home / "mobile.key"
        key.write_bytes(b"z"*20)
        key.chmod(0o600)
        code = mobile_code(key.read_bytes(), a.clock())
        token = client.post("/api/login", json={"code":code}).json()["token"]
        assert client.post("/api/login", json={"code":code}).status_code == 403
        assert client.post("/api/load", headers={"Authorization":"Bearer "+token}, json={}).json()["ok"]


def test_no_host_rebinding_cross_origin_form_posts_or_internal_errors(tmp_path):
    with running(tmp_path) as (client, panel, a):
        client.headers["Authorization"] = "Bearer " + a.redeem(a.ticket(), "mac")
        for h in ({"Origin":"null"}, {"Host":"bad.example"}, {"Origin":"http://localhost"}, {"Origin":""}):
            assert client.post("/api/load", headers=h, json={}).status_code == 403
        for value in ([], 1, "hello"):
            assert client.post("/api/load", json=value).status_code == 400
        assert client.post("/api/load", content="{}").status_code == 400
        assert client.post("/api/load", json={"value":"x" * 1_500_000}).status_code == 413
        assert client.post("/wechat/agent/heartbeat", json={}).status_code == 404
        panel.dispatch.assert_not_called()
        panel.dispatch.side_effect = ValueError("private test content")
        r = client.post("/api/load", json={})
        assert r.status_code == 400 and "private" not in r.text
        panel.dispatch.side_effect = RuntimeError("internal path")
        r = client.post("/api/load", json={})
        assert r.status_code >= 500 and "internal" not in r.text


def test_only_authenticated_enrollment_accepts_larger_audio_payloads(tmp_path):
    with running(tmp_path) as (client, panel, a):
        body = {"authorized":True,"sample":"x"*1_200_000}
        assert client.post("/api/enroll", json=body).status_code == 403
        client.headers["Authorization"] = "Bearer " + a.redeem(a.ticket(), "mac")
        assert client.post("/api/enroll", json=body).status_code == 200
        assert client.post("/api/preview", json=body).status_code == 413
        panel.dispatch.assert_called_once_with("enroll", body)


def test_background_polling_does_not_extend_an_idle_session(tmp_path):
    with running(tmp_path) as (client, panel, a):
        a.clock = lambda:1000
        session = a.redeem(a.ticket(), "mac")
        client.headers["Authorization"] = "Bearer "+session
        a.clock = lambda:3400
        assert client.post("/api/state", json={}).status_code == 200
        a.clock = lambda:3800
        assert client.post("/api/state", json={}).status_code == 403
        panel.dispatch.assert_called_once_with("state", {})


def test_only_static_assets_can_use_compression(tmp_path):
    with running(tmp_path) as (web, panel, access):
        for path in ("/", "/app.js", "/online.js", "/style.css", "/online.css"):
            plain = web.get(path, headers={"Accept-Encoding":"identity"})
            packed = web.get(path, headers={"Accept-Encoding":"br, gzip, deflate"})
            assert packed.headers.get("content-encoding") == "gzip"
            assert packed.headers["vary"] == "Accept-Encoding"
            assert packed.headers["cache-control"] == "no-store"
            assert int(packed.headers["content-length"]) < len(plain.content)
            assert packed.content == plain.content and "content-encoding" not in plain.headers
        for unsupported in ("br, gzip;q=0", "xgzip", "gzip;q=0.00", "identity", "*"):
            raw = web.get("/online.js", headers={"Accept-Encoding":unsupported})
            assert "content-encoding" not in raw.headers
        login = web.post("/api/login",json={"ticket":access.ticket()},headers={"Accept-Encoding":"gzip"})
        assert login.status_code == 200 and "content-encoding" not in login.headers
        panel.dispatch.return_value={"text":"private content"*10000}
        response = web.post("/api/messages",json={},headers={"Accept-Encoding":"gzip",
                            "Authorization":"Bearer "+login.json()["token"]})
        assert response.status_code == 200 and "content-encoding" not in response.headers


def test_rejected_upload_replies_before_the_body_and_bounds_the_wait(tmp_path):
    import socket
    from http.client import HTTPResponse
    with running(tmp_path) as (client, panel, _):
        host = client.headers["Host"]
        with socket.create_connection(("127.0.0.1", client.base_url.port), timeout=2) as sock:
            sock.sendall((f"POST /api/login HTTP/1.1\r\nHost: {host}\r\nOrigin: http://{host}\r\n"
                          "Content-Type: application/json\r\nContent-Length: 1500000\r\n\r\n").encode())
            with HTTPResponse(sock) as reply:
                reply.begin()
                assert reply.status == 413
                assert reply.getheader("Connection") == "close"
                assert reply.read() == b"{}"
            # A client can stop sending on receipt of the error or finish its upload.
            # Neither case may keep a slot until the normal 8-second read timeout.
            assert client.get("/").status_code == 200
            assert sock.recv(1) == b""
        panel.dispatch.assert_not_called()
