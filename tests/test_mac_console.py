"""The launcher sends credentials through pipes and never opens an unverified page."""
import io
import json
import os
import subprocess

import pytest

from scripts import mac_console as launcher

CFG = dict(target="owner@agent.example", jump="jump.example", port=8791)


def test_launcher_uses_private_configuration_and_loopback_only(tmp_path):
    conf = tmp_path / "config.json"
    conf.write_text(json.dumps(CFG))
    conf.chmod(0o600)
    assert launcher.settings(conf) == CFG
    command = launcher.ssh(CFG, "attach")
    assert command[0] == "/usr/bin/ssh"
    assert "127.0.0.1:8791:127.0.0.1:8791" in command
    assert all(v in command for v in ("BatchMode=yes","StrictHostKeyChecking=yes","ExitOnForwardFailure=yes"))
    assert command[-1].endswith(" -m wechat_agent.console attach")
    assert command[command.index("-J")+1] == CFG["jump"]
    assert "-L" not in launcher.ssh(CFG, "pair")
    assert "-J" not in launcher.ssh(dict(CFG, jump=""), "attach")
    for bad in [dict(target="-V"), dict(jump="bad; echo"), dict(port=0), dict(port=True), dict(port="0:22"),
                dict(extra="ignored")]:
        conf.write_text(json.dumps(dict(CFG, **bad)))
        with pytest.raises(ValueError):
            launcher.settings(conf)
    if os.name != "nt":
        conf.write_text(json.dumps(CFG))
        conf.chmod(0o644)
        with pytest.raises(ValueError):
            launcher.settings(conf)


class Tunnel:
    def __init__(self, output):
        self.stdout = io.BytesIO(output)
        self.stdin = io.BytesIO()
        self.returncode = None

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.returncode = 0
        return self.returncode


@pytest.mark.parametrize("video", [False, True])
def test_ticket_in_fragment_only_and_shutdown_on_exit(video, monkeypatch):
    token = b"a"*43
    tunnel = Tunnel(token + b"\n")
    monkeypatch.setattr(launcher.select, "select", lambda *args:([tunnel.stdout], [], []))
    monkeypatch.setattr(subprocess, "Popen", lambda *a,**kw:tunnel)
    with launcher.session(CFG, video) as (link, proc):
        assert link == "http://127.0.0.1:8791/#" + token.decode() + (".video" if video else "")
        assert proc.poll() is None
    assert tunnel.stdin.closed and tunnel.stdout.closed and tunnel.poll() == 0
    for output in (b"", b"http://bad.example", token + b".wrong", b"+"*43):
        tunnel = Tunnel(output)
        with pytest.raises(RuntimeError):
            with launcher.session(CFG, video):
                pytest.fail("Untrusted link opened")
        assert tunnel.stdin.closed


def test_pairing_uses_only_ssh_and_local_helper_pipes(monkeypatch):
    data = dict(otp="otpauth://totp/Example?secret=sample", url="http://127.0.0.1:8792/")
    seen = []

    def run(argv, **kw):
        assert "sample" not in " ".join(map(str, argv))
        seen.append(argv[0])
        if argv[0] == "/usr/bin/ssh":
            assert " -m wechat_agent.console pair" in argv[-1]
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(data).encode())
        assert json.loads(kw["input"]) == data
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", run)
    launcher.pair(CFG)
    assert len(seen) == 2 and seen[1] == str(launcher.HELPER)
