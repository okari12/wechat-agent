"""Exercise the optional mobile bridge without any real tailnet."""
from contextlib import contextmanager
import json
import threading
import time

import httpx
import pytest

from console_fixtures import panel
from test_console_tls import mobile_setup
from test_console_hosting import free_port
from wechat_agent.console.hosting import start
from wechat_agent.console.access import mobile_code

LOCAL = "127.0.0.1"


def settings(home, cfg, **extra):
    port = free_port()
    values = dict(bind=LOCAL, port=port, server=LOCAL, server_port=cfg["port"])
    values.update(extra)
    (home/"bridge.json").write_text(json.dumps(values))
    return values


@contextmanager
def bridge(panel, home, cfg):
    from scripts.console_bridge import make_bridge
    opts = settings(home, cfg)
    url = f'http://{LOCAL}:{opts["port"]}'
    cfg["origin"] = url
    (home/"listen.json").write_text(json.dumps(dict(port=free_port(), mobile=cfg)))
    app = start(panel.rt)
    try:
        with make_bridge(home) as relay:
            worker = threading.Thread(target=relay.serve_forever, args=(0.02,),daemon=True)
            worker.start()
            try:
                with httpx.Client(trust_env=False, base_url=url, headers={"Origin":url},timeout=4) as client:
                    yield client
            finally:
                relay.shutdown()
                worker.join(1)
    finally:
        app.close()


def test_private_bridge_passes_only_authorized_console_requests(panel, mobile_setup):
    home, cfg = mobile_setup
    with bridge(panel, home, cfg) as web:
        page = web.get("/")
        assert 'data-online="phone"' in page.text and page.headers["cache-control"] == "no-store"
        assert "frame-ancestors" in page.headers["content-security-policy"]
        assert web.get("/health").status_code == 404
        assert web.post("/wechat/agent/heartbeat", json={}).status_code == 404
        assert web.get("/", headers={"Host":"invalid.test"}).status_code == 403
        assert web.post("/api/login", json={}, headers={"Origin":"http://attacker.invalid"}).status_code == 403
        assert web.post("/api/login", content="{}").status_code == 400
        assert web.post("/api/load", json={}).status_code == 403
        code = mobile_code((home/"mobile.key").read_bytes(), time.time())
        res = web.post("/api/login", json={"code":code})
        web.headers["Authorization"] = "Bearer " + res.json()["token"]
        assert web.post("/api/load", json={}).json()["online"]
        assert web.post("/api/start", json={}).status_code == 400
        assert web.post("/api/exit", json={}).status_code == 200
        assert web.post("/api/load", json={}).status_code == 403


def test_unreachable_backend_never_falls_back_to_local(mobile_setup):
    home, cfg = mobile_setup
    from scripts.console_bridge import make_bridge
    settings(home,cfg,server_port=free_port())
    with make_bridge(home) as srv:
        thread = threading.Thread(target=srv.serve_forever,args=(0.02,), daemon=True)
        thread.start()
        try:
            result = httpx.get(f"http://{LOCAL}:{srv.server_port}/app.js",trust_env=False)
            assert result.status_code == 503 and "private" not in result.text
        finally:
            srv.shutdown()
            thread.join(1)


@pytest.mark.parametrize("patch", [dict(bind="0.0.0.0"), dict(bind="8.8.8.8"), dict(bind="::"),
                                   dict(server="8.8.8.8"), dict(server="public.example"),
                                   dict(port=22), dict(server_port=0), dict(extra=True)])
def test_relay_cannot_expose_a_public_endpoint_or_forward_to_public_target(mobile_setup,patch):
    from scripts.console_bridge import make_bridge
    home, cfg = mobile_setup
    settings(home,cfg,**patch)
    with pytest.raises(ValueError):
        make_bridge(home)


def test_untrusted_client_is_rejected_over_a_real_connection(panel,mobile_setup):
    from scripts.console_bridge import make_bridge
    home, cfg = mobile_setup
    opts = settings(home, cfg)
    cfg["origin"] = f'http://{LOCAL}:{opts["port"]}'
    (home / "listen.json").write_text(json.dumps(dict(port=free_port(),mobile=cfg)))
    app = start(panel.rt)
    try:
        assert len(app.listeners) == 2
        (home / "bridge.key").write_bytes((home / "wrong.key").read_bytes())
        (home / "bridge.pem").write_bytes((home / "wrong.pem").read_bytes())
        with make_bridge(home) as srv:
            thread = threading.Thread(target=srv.serve_forever,args=(0.02,), daemon=True)
            thread.start()
            try:
                assert httpx.get(cfg["origin"]+"/",trust_env=False,timeout=3).status_code == 503
            finally:
                srv.shutdown()
                thread.join(1)
    finally:
        app.close()


def test_mobile_bridge_passes_compressed_static_resources_only(panel,mobile_setup):
    home, cfg = mobile_setup
    with bridge(panel, home, cfg) as web:
        raw = web.get("/online.js", headers={"Accept-Encoding":"gzip;q=0"})
        packed = web.get("/online.js", headers={"Accept-Encoding":"gzip, deflate"})
        assert packed.headers.get("content-encoding") == "gzip"
        assert packed.headers["vary"] == "Accept-Encoding"
        assert "content-encoding" not in raw.headers
        assert packed.content == raw.content and b"launchOnline" in packed.content
        assert int(packed.headers["content-length"]) < 0.5 * len(raw.content)
        code = mobile_code((home/"mobile.key").read_bytes(), time.time())
        login = web.post("/api/login", json={"code":code})
        assert login.status_code == 200 and "content-encoding" not in login.headers


def test_bridge_rejects_uploads_without_opening_a_backend_connection(panel, mobile_setup, monkeypatch):
    from unittest.mock import Mock
    upstream = Mock(side_effect=AssertionError("unexpected upstream request"))
    monkeypatch.setattr("scripts.console_bridge.HTTPSConnection", upstream)
    with bridge(panel, *mobile_setup) as web:
        body = {"sample":"x" * 1_500_000}
        for path, status in (("preview", 413), ("enroll", 403)):
            response = web.post("/api/" + path, json=body)
            assert response.status_code == status
            assert response.headers["connection"] == "close"
    upstream.assert_not_called()
