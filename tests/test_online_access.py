"""Separate, revocable access for the online console."""
from concurrent.futures import ThreadPoolExecutor
import os

import pytest


def issuer(tmp_path, now=1000):
    from wechat_agent.console.access import Access
    return Access(tmp_path / ".console", clock=lambda: now)


def test_short_lived_login_is_single_use_and_restricted_to_its_origin(tmp_path):
    a = issuer(tmp_path)
    ticket = a.ticket()
    assert len(ticket) == 43
    assert not a.valid(ticket, "mac")
    assert not a.redeem(ticket, "phone")
    session = a.redeem(ticket, "mac")
    assert session != ticket and session and a.valid(session, "mac")
    assert not a.redeem(ticket, "mac")
    assert not issuer(tmp_path).valid(session, "phone")
    assert issuer(tmp_path).valid(session, "mac")
    assert not issuer(tmp_path, 55000).valid(session, "mac")
    assert not issuer(tmp_path, 1200).redeem(a.ticket(), "mac")
    a.revoke(session, "phone")
    assert a.valid(session, "mac")
    a.revoke(session, "mac")
    assert not a.valid(session, "mac")


def test_no_plaintext_credentials_and_no_reuse_across_workers(tmp_path):
    a = issuer(tmp_path)
    ticket = a.ticket()
    with ThreadPoolExecutor(5) as workers:
        sessions = list(workers.map(lambda _: issuer(tmp_path).redeem(ticket, "mac"), range(10)))
    assert sum(bool(s) for s in sessions) == 1
    token = next(s for s in sessions if s)
    for f in (tmp_path / ".console").iterdir():
        if f.is_file():
            assert token.encode() not in f.read_bytes() and ticket.encode() not in f.read_bytes()
    if os.name != "nt":
        assert (tmp_path / ".console").stat().st_mode & 0o077 == 0


def test_mobile_code_uses_local_seed_rejects_replay_and_limits_guesses(tmp_path):
    from wechat_agent.console.access import mobile_code
    # RFC 6238, SHA-1, last six digits.
    seed = b"12345678901234567890"
    assert mobile_code(seed, 59) == "287082"
    a = issuer(tmp_path, 59)
    assert not a.mobile("287082")
    seed_path = tmp_path / ".console" / "mobile.key"
    seed_path.write_bytes(seed)
    seed_path.chmod(0o600)
    session = a.mobile("287082")
    assert session and a.valid(session, "phone")
    assert not a.valid(session, "mac")
    assert not issuer(tmp_path, 61).mobile("287082")
    b = issuer(tmp_path, 120)
    for _ in range(10):
        assert not b.mobile("000000")
    assert not b.mobile(mobile_code(seed, 120))
    assert issuer(tmp_path, 250).mobile(mobile_code(seed, 250))


def test_expiry_bad_input_and_explicit_revocation(tmp_path):
    a = issuer(tmp_path)
    for bad in (None, "", [], 123, "é"*43, "z"*42, "a"*400):
        assert not a.redeem(bad, "mac")
        assert not a.valid(bad, "mac")
        assert not a.mobile(bad)
    session = a.redeem(a.ticket(), "mac")
    assert not issuer(tmp_path, 4001).valid(session, "mac")
    assert not issuer(tmp_path, 999).valid(session, "mac")
    old = a.ticket()
    a.revoke_all()
    assert not a.redeem(old, "mac")
    assert not a.valid(session, "mac")


def test_access_refuses_a_linked_storage_directory(tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX management node")
    (tmp_path / ".console").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises((RuntimeError, OSError, ValueError)):
        issuer(tmp_path)


def test_mac_tunnel_follows_only_its_session_and_does_not_refresh_idle_time(tmp_path):
    a = issuer(tmp_path)
    ticket = a.ticket()
    assert a.connected(ticket)
    assert not issuer(tmp_path,1100).connected(ticket)
    session = a.redeem(ticket, "mac")
    other = a.redeem(a.ticket(), "mac")
    assert issuer(tmp_path, 3600).connected(ticket)
    assert not issuer(tmp_path, 3701).connected(ticket)
    assert not a.connected(session)
    a.detach(session)
    assert a.valid(session, "mac")
    a.detach(ticket)
    assert not a.valid(session, "mac")
    assert a.valid(other, "mac")
    assert not a.connected(ticket)
    unused = a.ticket()
    a.detach(unused)
    assert not a.redeem(unused, "mac")
    ticket = a.ticket()
    a.revoke(a.redeem(ticket, "mac"), "mac")
    assert not a.connected(ticket)


def test_ssh_command_closes_login_on_eof_and_browser_exit(tmp_path):
    from wechat_agent.console.__main__ import attach
    a = issuer(tmp_path)
    sessions = []

    def login(ticket):
        sessions.append(a.redeem(ticket, "mac"))
        assert a.valid(sessions[-1], "mac")

    attach(a, login, lambda: True)
    assert not a.valid(sessions[-1], "mac")

    def logout():
        a.revoke(sessions[-1], "mac")
        return False

    attach(a, login, logout)
    assert len(sessions) == 2
    assert not a.valid(sessions[-1], "mac")


def test_pairing_only_reads_an_enabled_mobile_listener_on_the_management_host(tmp_path, monkeypatch):
    import base64
    from types import SimpleNamespace
    from urllib.parse import urlsplit, parse_qs
    from wechat_agent.console import __main__ as cli, mobile
    from wechat_agent.console.access import mobile_code
    a = issuer(tmp_path)
    key = a.home / "mobile.key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    monkeypatch.setattr(cli, "_config", lambda home:({}, None))
    with pytest.raises(ValueError):
        cli.pair(a.home)
    origin = "http://127.0.0.1:8792"
    monkeypatch.setattr(cli, "_config", lambda home:({"mobile": {"origin":origin}}, None))
    monkeypatch.setattr(mobile, "load", lambda home, values: SimpleNamespace(**values))
    data = cli.pair(a.home)
    u = urlsplit(data["otp"])
    assert u.scheme == "otpauth" and u.netloc == "totp" and u.path.endswith(":Owner")
    q = parse_qs(u.query)
    assert q["issuer"] == ["WeChat Agent"]
    raw = q["secret"][0]
    decoded = base64.b32decode(raw + "="*((-len(raw)) % 8))
    assert a.mobile(mobile_code(decoded, 1000))
    assert data["url"] == origin + "/"
    assert raw not in data["url"]
