"""Controller behavior on real temporary trees, with simulated systemd."""
import json
import os

import pytest
from test_release_switch import OLD, NEW, Service, release, setup


def simulate(layout, old, new, service, monkeypatch):
    from scripts import release_linux as controller
    house = layout.base / "wheels"
    house.mkdir()
    (house / "requirements.lock").write_text("test==1 --hash=sha256:" + "0" * 64 + "\n")
    monkeypatch.setattr(controller, "check_lock", lambda path: "1" * 64)
    monkeypatch.setattr(controller, "target_sha", lambda repo: NEW)
    monkeypatch.setattr(controller, "diff", lambda *args: ["wechat_agent/core/session.py"])
    calls = []
    def build(repo, revision, base, wheels):
        assert revision == NEW and wheels == house
        calls.append(revision)
        return new
    monkeypatch.setattr(controller, "prepare", build)
    service.pid = os.getpid
    service.healthy = lambda folder, timeout=15: True
    service.working_dir = lambda pid: old
    return lambda: controller.run(layout, layout.shared, service), calls


def test_busy_reuses_checked_release_then_skips_unchanged(setup, monkeypatch):
    layout, old, new, host = setup
    run, builds = simulate(*setup, monkeypatch)
    host.busy = True
    assert run() == "deferred"
    assert layout.current.resolve() == old and builds == [NEW]
    host.busy = False
    assert run() == "active"
    assert run() == "unchanged" and builds == [NEW]
    assert layout.current.resolve() == new
    assert host.events.count("stop") == 1


@pytest.mark.parametrize("failure", ["dependencies", "probe", "tests", "privacy"])
def test_rejected_release_does_not_repeat_or_touch_running_version(setup, monkeypatch, failure):
    from scripts import release_linux as controller
    layout, old, new, host = setup
    run, builds = simulate(*setup, monkeypatch)
    def reject(*args):
        raise controller.StageError(failure)
    monkeypatch.setattr(controller, "prepare", reject)
    assert run() == "rejected"
    assert run() == "blocked"
    assert layout.current.resolve() == old and not host.events
    info = json.loads((layout.state / "release.json").read_text())
    assert info["phase"] == "rejected" and info["reason"] == failure and info["target"] == NEW


@pytest.mark.parametrize("files", [["README.md", "tests/test_foo.py", "docs/help.md"],
                                   ["scripts/console/app.js", "scripts/console/style.css"],
                                   ["adapters/windows_wechat/voice.py"]])
def test_non_runtime_publishes_assets_without_restarting_agent(setup, monkeypatch, files):
    from scripts import release_linux as controller
    layout, old, new, host = setup
    run, calls = simulate(*setup, monkeypatch)
    monkeypatch.setattr(controller, "diff", lambda *args: files)
    assert run() == "active"
    assert layout.current.resolve() == new and calls == [NEW]
    assert "hold" not in host.events and "stop" not in host.events and "start" not in host.events
    assert json.loads((layout.state / "release.json").read_text())["running"] == OLD


@pytest.mark.parametrize("files", [["pyproject.toml"], ["scripts/console/app.js", "skills/test.md"],
                                   ["wechat_agent/__init__.py"], ["scripts/new.py"], ["unknown"]])
def test_unknown_changes_require_a_real_switch(files):
    from scripts.release_linux import runtime_change
    assert runtime_change(files)


def test_reuse_does_not_accept_modified_artifact(setup, monkeypatch):
    layout, old, new, host = setup
    run, calls = simulate(*setup, monkeypatch)
    host.busy = True
    assert run() == "deferred"
    (new / "code").write_text("changed")
    host.busy = False
    assert run() == "rejected"
    assert layout.current.resolve() == old and "stop" not in host.events


def test_checkout_change_during_tests_prevents_obsolete_activation(setup, monkeypatch):
    from scripts import release_linux as controller
    layout, old, new, host = setup
    run, calls = simulate(*setup, monkeypatch)
    updates = iter([NEW, "dd" * 20])
    monkeypatch.setattr(controller, "target_sha", lambda repo: next(updates))
    assert run() == "superseded"
    assert not host.events and layout.current.resolve() == old


def test_retention_never_removes_unknown_running_or_previous_release(setup, monkeypatch):
    from scripts import release_linux as controller
    layout, old, new, host = setup
    run, calls = simulate(*setup, monkeypatch)
    retired = release(layout.base, "03" * 20)
    running = release(layout.base, "04" * 20)
    modified = release(layout.base, "05" * 20)
    (modified / "foreign").write_text("keep")
    spare = release(layout.base, "06" * 20)
    (spare / ".env").write_text("keep")
    outside = layout.shared / ("123456789012-abcdefgh")
    outside.mkdir()
    (layout.base / outside.name).symlink_to(outside)
    assert run() == "active"
    controller.prune(layout, running=running, keep=0)
    assert not retired.exists() and running.exists() and old.exists() and new.exists()
    assert modified.exists() and spare.exists() and outside.exists()
    assert (layout.shared / "data/chat").read_text() == "old"


def test_trace_uses_process_code_when_only_static_assets_advance(tmp_path, monkeypatch):
    from wechat_agent.config import AgentConfig
    from wechat_agent.observability import writer
    root = release(tmp_path, OLD)
    fake = root / "wechat_agent/observability/writer.py"
    fake.parent.mkdir(parents=True)
    fake.write_text("")
    monkeypatch.setattr(writer, "__file__", str(fake))
    shared = tmp_path / "data"
    (shared / "deploy_state").mkdir(parents=True)
    (root / "data").symlink_to(shared)
    (shared / "deploy_state/deployed_sha").write_text(NEW)
    recorder = writer.Recorder(AgentConfig(data_dir=shared))
    try:
        assert recorder._version() == OLD[:12]
    finally:
        recorder.close()


def test_non_runtime_requires_healthy_matching_process(setup, monkeypatch):
    from scripts import release_linux as controller
    layout, old, new, host = setup
    run, _ = simulate(*setup, monkeypatch)
    monkeypatch.setattr(controller, "diff", lambda *args: ["docs/readme.md"])
    host.working_dir = lambda pid: layout.shared
    assert run() == "active" and "stop" in host.events


def test_only_fast_forward_and_non_runtime_renames_consider_both_sides(tmp_path):
    import subprocess
    from scripts.release_linux import diff
    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(tmp_path), "-c", "user.name=test", "-c", "user.email=test@example.org",
             "-c", "commit.gpgsign=false", *args], text=True).strip()
    git("init", "-q")
    (tmp_path / "old.py").write_text("content")
    git("add", "old.py")
    git("commit", "-qm", "first")
    first = git("rev-parse", "HEAD")
    (tmp_path / "docs").mkdir()
    git("mv", "old.py", "docs/file.md")
    git("commit", "-qm", "second")
    second = git("rev-parse", "HEAD")
    assert set(diff(tmp_path, first, second)) == {"old.py", "docs/file.md"}
    with pytest.raises(subprocess.CalledProcessError):
        diff(tmp_path, second, first)


def test_existing_admin_receipt_is_optional_private_and_best_effort(setup, monkeypatch):
    from scripts import release_linux as controller
    from types import SimpleNamespace
    layout, old, new, host = setup
    run, calls = simulate(*setup, monkeypatch)
    assert run() == "active"
    cfg = SimpleNamespace(host="127.0.0.1", port=8000, agent_token="test-only", admin_user_id="private")
    sent = []

    class Local:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 8000)
        def request(self, method, path, body, headers):
            assert (method, path) == ("POST", "/wechat/agent/admin/notify")
            assert headers["Authorization"] == "Bearer test-only"
            msg = json.loads(body)
            assert set(msg) == {"text"} and "private" not in msg["text"]
            sent.append(msg["text"])
        def close(self):
            pass
        def getresponse(self):
            raise OSError("unavailable")
    monkeypatch.setattr(controller, "HTTPConnection", Local)
    monkeypatch.setattr(controller.subprocess, "check_output", lambda *a, **k: "release note")
    for result in ("unchanged", "blocked", "deferred", "superseded", "recovery_pending"):
        controller.receipt(cfg, layout, layout.shared, result)
    assert not sent
    controller.receipt(cfg, layout, layout.shared, "active")
    assert sent == ["release note"]
    cfg.agent_token = ""
    controller.receipt(cfg, layout, layout.shared, "active")
    assert len(sent) == 1
    assert layout.current.resolve() == new


def test_bad_profile_probe_stops_release_before_pausing_delivery(setup, monkeypatch):
    from scripts.release_stage import StageError
    layout, old, new, host = setup
    run, _ = simulate(*setup, monkeypatch)
    def broken(folder):
        raise StageError("voice_preflight")
    host.preflight = broken
    assert run() == "rejected" and run() == "blocked"
    assert not host.events and layout.current.resolve() == old
    assert json.loads((layout.state / "release.json").read_text())["reason"] == "voice_preflight"
