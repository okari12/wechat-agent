"""Real two-way TLS with ephemeral, unrelated leaf keys on loopback."""
from contextlib import closing
import json
import os
import shutil
import socket
import ssl
import subprocess
import time

import httpx
import pytest

from console_fixtures import panel
from wechat_agent.console.access import mobile_code
from wechat_agent.console.hosting import start
from test_console_hosting import configured, free_port

LOCAL = "127.0.0.1"


def certificate(home, name, purpose):
    if not shutil.which("openssl"):
        pytest.skip("requires OpenSSL for test fixture generation")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                    "-nodes", "-days", "1", "-keyout", str(home / (name+".key")),
                    "-out", str(home / (name+".pem")), "-subj", "/CN=" + name,
                    "-addext", "basicConstraints=critical,CA:FALSE", "-addext", "keyUsage=critical,digitalSignature",
                    "-addext", "extendedKeyUsage="+purpose, "-addext", "subjectAltName=IP:127.0.0.1"],
                   check=True, capture_output=True)
    (home / (name+".key")).chmod(0o600)


@pytest.fixture
def mobile_setup(panel):
    cfg = dict(bind=LOCAL, peer=LOCAL, port=free_port(), origin="http://127.0.0.1:8792")
    home = configured(panel, dict(port=free_port(), mobile=cfg))
    certificate(home, "server", "serverAuth")
    certificate(home, "bridge", "clientAuth")
    certificate(home, "wrong", "clientAuth")
    seed = home / "mobile.key"
    seed.write_bytes(os.urandom(32))
    seed.chmod(0o600)
    return home, cfg


def client(home, cfg, identity=None):
    context = ssl.create_default_context(cafile=str(home/"server.pem"))
    if identity:
        context.load_cert_chain(home / (identity+".pem"), home / (identity+".key"))
    return httpx.Client(base_url=f'https://{LOCAL}:{cfg["port"]}', timeout=3, trust_env=False, verify=context,
                        headers={"Host": cfg["origin"].split("//")[1], "Origin": cfg["origin"]})


def test_tls_rejects_plaintext_absent_or_unrelated_certificate_then_accepts_phone(panel, mobile_setup):
    home, cfg = mobile_setup
    app = start(panel.rt)
    try:
        assert len(app.listeners) == 2
        for identity in (None, "wrong"):
            with client(home, cfg, identity) as conn, pytest.raises(httpx.HTTPError):
                conn.get("/")
        with pytest.raises(httpx.HTTPError):
            httpx.get(f'http://{LOCAL}:{cfg["port"]}/', timeout=2, trust_env=False)
        with client(home, cfg, "bridge") as conn:
            assert 'data-online="phone"' in conn.get("/").text
            assert conn.post("/api/load", json={}).status_code == 403
            code = mobile_code((home / "mobile.key").read_bytes(), time.time())
            token = conn.post("/api/login", json={"code":code}).json()["token"]
            conn.headers["Authorization"] = "Bearer " + token
            assert conn.post("/api/load", json={}).json()["online"]
            assert conn.post("/api/load", headers={"Origin":"https://invalid"}, json={}).status_code == 403
        with closing(socket.create_connection((LOCAL, cfg["port"]))) as idle:
            # A slow handshake must not block other requests.
            with client(home, cfg, "bridge") as conn:
                assert conn.get("/").status_code == 200
    finally:
        app.close()


@pytest.mark.parametrize("bad", [{"bind":"0.0.0.0"}, {"bind":"example.org"}, {"peer":"0.0.0.0"},
                                 {"peer":"8.8.8.8"}, {"origin":"https://public.invalid"},
                                 {"origin":"http://127.0.0.1:8792/foo"}, {"port":443}])
def test_invalid_mobile_settings_leave_only_the_ssh_entry_alive(panel, mobile_setup, bad):
    home, cfg = mobile_setup
    (home/"listen.json").write_text(json.dumps(dict(port=free_port(), mobile=dict(cfg, **bad))))
    app = start(panel.rt)
    try:
        assert len(app.listeners) == 1
    finally:
        app.close()


def test_private_bridge_requires_a_shared_address_and_specific_peers(mobile_setup):
    from wechat_agent.console.mobile import load
    home, cfg = mobile_setup
    # The repository's reserved synthetic overlay address, with no network activity.
    values = dict(cfg, bind="10.0.0.8", peer="10.0.0.9", origin="http://100.64.0.1:8792")
    assert load(home, values).origin == values["origin"]
    for invalid in (dict(bind="127.0.0.1"), dict(peer="127.0.0.1"), dict(origin="http://8.8.8.8:8792")):
        with pytest.raises(ValueError):
            load(home, dict(values, **invalid))
