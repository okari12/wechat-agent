"""Only a disposable in-process loopback server. Public resolution is exercised offline."""
from __future__ import annotations

import json
import logging
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from wechat_agent.v3.mcp import Mount, client, transport
from wechat_agent.v3.policy.egress import Egress

from .support import ROOM
from .test_mcp import SENTINEL, STEPS, declaration

SESSION = "local-fixture-session-913"
SECOND = "local-fixture-header-31"


def settings(url, private=True, auth=True):
    srv = {"transport": "http", "trusted_private": private, "url": url, "tools": {"notices": declaration()}}
    if auth:
        srv.update(token_env="MCP_HTTP_TEST", headers_env={"X-Read-Key": "MCP_HEADER_TEST"})
    return {"servers": {"campus": srv},
            "groups": [{"account": "account", "peer": "a", "tools": ["campus.notices"]}]}


def request(route, timeout=4):
    return client.call(route, {"query": "图书馆"}, timeout, lambda: None, boundary=Egress.bind("查公告"))


@pytest.fixture(autouse=True)
def credentials(monkeypatch):
    monkeypatch.setenv("MCP_HTTP_TEST", SENTINEL)
    monkeypatch.setenv("MCP_HEADER_TEST", SECOND)


@pytest.fixture
def peer():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = msg["method"]
            requests.append((method, self.headers))
            code, result, mime = 200, None, "application/json"
            if self.path == "/redirect":
                code = 307
            elif self.path == "/denied":
                code = 403
            elif self.path == "/busy":
                code = 429
            elif method == "initialize":
                result = {"capabilities": {"tools": {}}, "protocolVersion": client.VERSION}
            elif method == "notifications/initialized":
                code = 202
            elif method == "tools/list":
                result = {"tools": [{"name": "notices", "inputSchema": declaration()["inputSchema"]}]}
            else:
                mime = "text/event-stream" if self.path == "/stream" else mime
                text = {"/echo": SENTINEL, "/header": SECOND, "/session": SESSION}.get(self.path, "周五闭馆")
                result = {"content": [{"type": "text", "text": text}]}
            raw = json.dumps({"jsonrpc": "2.0", "result": result, "id": msg.get("id")}).encode() if result else b""
            if mime == "text/event-stream":
                raw = b": keepalive\r\n\r\nevent: message\r\ndata: " + raw + b"\r\n\r\n"
            self.send_response(code)
            self.send_header("Content-Type", mime)
            self.send_header("Set-Cookie", "private=" + SECOND)
            self.send_header("X-Fixture", SENTINEL)
            if method == "initialize":
                self.send_header("Mcp-Session-Id", SESSION)
            if code == 307:
                self.send_header("Location", "/no")
            size = transport.MAX_META + 1 if self.path == "/oversize" else len(raw)
            self.send_header("Content-Length", str(size))
            self.end_headers()
            self.wfile.write(raw)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            thread.join(timeout=1)
            assert not thread.is_alive()


@pytest.mark.parametrize(("path", "expected"), [
    ("json", "ok"), ("stream", "ok"), ("echo", "policy_denied"), ("header", "policy_denied"),
    ("session", "policy_denied"), ("denied", "permission_denied"), ("redirect", "service_unavailable"),
    ("busy", "rate_limited"), ("oversize", "media_too_large"),
])
def test_explicit_http_loopback_is_pinned_no_cookie_no_redirect_no_debug_leaks(tmp_path, caplog, peer, path, expected):
    url, requests = peer
    cfg = tmp_path / "mcp.json"
    cfg.write_text(json.dumps(settings(url + "/" + path)))
    route = Mount(cfg).groups[ROOM.key][0]
    with caplog.at_level(logging.DEBUG):
        got = request(route)
    assert got.code == expected
    assert got.text == ("周五闭馆" if expected == "ok" else "")
    assert [method for method, _ in requests] == (STEPS if expected in {"ok", "policy_denied"} else STEPS[:1])
    for method, headers in requests:
        assert headers["Authorization"] == "Bearer " + SENTINEL and headers["X-Read-Key"] == SECOND
        assert headers["Cookie"] is None and headers["Host"] == url.split("//")[1]
        assert headers["Mcp-Session-Id"] == (None if method == "initialize" else SESSION)
        assert headers["MCP-Protocol-Version"] == (None if method == "initialize" else client.VERSION)
    assert all(secret not in str((caplog.text, got.text, got.code, route)) for secret in (SENTINEL, SECOND, SESSION))


@pytest.mark.parametrize(("url", "private"), [
    ("file:///etc/example", False), ("http://127.0.0.1:8080/mcp", False),
    ("https://example.org:8080/mcp", False), ("https://example.org/mcp?token=x", False),
    ("http://example.org/mcp", False), ("https://user:pass@example.org/mcp", False),
    ("http://169.254.169.254:80/mcp", True), ("http://0.0.0.0:8000/mcp", True),
    ("http://192.168.1.1/mcp", True), ("http://example.org:8080/mcp", True),
    ("http://8.8.8.8:8080/mcp", True), ("http://[::1%lo]:8888/mcp", True),
])
def test_untrusted_destination_rejected_at_load(url, private):
    with pytest.raises(ValueError, match="^invalid_mcp_config$"):
        Mount(settings(url, private))


def test_public_mixed_dns_rejected_before_http(monkeypatch):
    route = Mount(settings("https://news.example.org/mcp", False)).groups[ROOM.key][0]
    calls = []

    def resolve(host, port, **kw):
        calls.append((host, port))
        return [(0, 0, 0, "", (ip, port)) for ip in ("8.8.8.8", "192.168.1.1")]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(transport.HTTP, "_request", lambda *args: pytest.fail("unexpected HTTP"))
    assert request(route).code != "ok" and calls == [("news.example.org", 443)]


def test_ip_pinned_preserving_original_host_and_tls_name(monkeypatch):
    route = Mount(settings("https://news.example.org/mcp", False)).groups[ROOM.key][0]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("8.8.8.8", 443))])
    pinned = []

    async def check(self, url, host, headers, data, limit):
        pinned.append((url.host, host, headers["Host"]))
        raise transport.Fault("permission_denied")

    monkeypatch.setattr(transport.HTTP, "_request", check)
    assert request(route).code == "permission_denied"
    assert pinned == [("8.8.8.8", "news.example.org", "news.example.org")]
