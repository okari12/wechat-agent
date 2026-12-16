"""Fault-injection tests run on two disposable releases and a fake service."""
import json

import pytest


OLD, NEW = "ab" * 20, "cd" * 20


def release(base, revision):
    from scripts import release_stage as stage
    folder = base / (revision[:12] + "-abcdefgh")
    folder.mkdir()
    (folder / "personas").mkdir()
    (folder / "scripts").mkdir()
    (folder / "scripts/release_linux.py").write_text("present")
    executable = folder / ".venv/bin/wechat-agent-server"
    executable.parent.mkdir(parents=True)
    executable.write_text("service")
    executable.chmod(0o755)
    (folder / "code").write_text(revision)
    tree = stage._digest(stage._fingerprint(folder))
    (folder / ".release.json").write_text(json.dumps(
        dict(sha=revision, tree=tree, tests="10 passed", lock="1" * 64, adapter="f" * 16)))
    return folder


class Service:
    def __init__(self):
        self.events = []
        self.busy = False
        self.failed = set()

    def preflight(self, folder):
        pass

    def hold(self):
        self.events.append("hold")
        return not self.busy

    def resume(self):
        self.events.append("resume")

    def stop(self):
        self.events.append("stop")

    def start(self):
        self.events.append("start")

    def healthy(self, folder):
        self.events.append("health:" + folder.name[:2])
        return folder.name[:2] not in self.failed


@pytest.fixture
def setup(tmp_path):
    from scripts.release_switch import Layout
    home, shared = tmp_path / "versions", tmp_path / "persistent"
    home.mkdir()
    state = shared / "data/deploy_state"
    state.mkdir(parents=True)
    (shared / ".env").write_text("do-not-copy")
    (shared / "data/chat").write_text("old")
    (shared / "personas/.voices").mkdir(parents=True)
    (shared / "personas/.voices/bound.txt").write_text("original")
    (shared / "data/.voices").mkdir()
    (shared / "data/.voices/bound.txt").write_text("updated")
    (shared / ".venv-browser").mkdir()
    (state / "deployed_sha").write_text(OLD)
    old = release(home, OLD)
    new = release(home, NEW)
    layout = Layout(home, shared)
    layout.attach(old)
    (home / "current").symlink_to(old)
    return layout, old, new, Service()


def test_busy_defers_and_success_keeps_shared_state(setup):
    layout, old, new, host = setup
    host.busy = True
    assert not layout.activate(new, NEW, host)
    assert host.events == ["hold"] and layout.current.resolve() == old
    assert not (layout.state / "failed_sha").exists()
    host.busy = False
    assert layout.activate(new, NEW, host)
    assert host.events[1:] == ["hold", "stop", "start", "health:cd", "resume"]
    assert layout.current.resolve() == new and (layout.base / "previous").resolve() == old
    assert (new / "data/chat").samefile(old / "data/chat")
    assert (new / ".venv-browser").samefile(old / ".venv-browser")
    assert (new / "data/.voices/bound.txt").samefile(old / "data/.voices/bound.txt")
    assert (layout.shared / "personas/.voices/bound.txt").read_text() == "original"
    assert not (new / "personas/.voices").exists()
    assert (new / ".env").samefile(old / ".env")
    assert (layout.state / "deployed_sha").read_text().strip() == NEW
    assert not layout.pending.exists()
    assert layout.activate(new, NEW, host) and host.events.count("stop") == 1


def test_failed_health_restores_previous_venv_without_rewinding_messages(setup):
    layout, old, new, host = setup
    host.failed.add("cd")
    probe = host.healthy

    def during(folder):
        if folder == new:
            (folder / "data/chat").write_text("arrived-after-activation")
        return probe(folder)

    host.healthy = during
    assert not layout.activate(new, NEW, host)
    assert layout.current.resolve() == old
    assert layout.current.joinpath(".venv").samefile(old / ".venv")
    assert (old / "data/chat").read_text() == "arrived-after-activation"
    assert host.events == ["hold", "stop", "start", "health:cd", "stop", "start", "health:ab", "resume"]
    assert (layout.state / "failed_sha").read_text().strip() == NEW
    assert (layout.state / "deployed_sha").read_text().strip() == OLD
    assert json.loads((layout.shared / "data/auto_merge_paused.json").read_text())["paused"]
    assert not layout.pending.exists()


def test_crash_between_pointer_and_health_uses_durable_intent(setup):
    layout, old, new, host = setup
    def crash():
        raise SystemExit
    host.start = crash
    with pytest.raises(SystemExit):
        layout.activate(new, NEW, host)
    assert layout.pending.exists() and layout.current.resolve() == new
    host = Service()
    assert layout.recover(host)
    assert not layout.pending.exists() and layout.current.resolve() == old
    assert "health:ab" in host.events and not layout.recover(host)


def test_no_false_success_when_rollback_cannot_start(setup):
    from scripts.release_stage import StageError
    layout, old, new, host = setup
    host.failed.update({"cd", "ab"})
    with pytest.raises(StageError, match="rollback"):
        layout.activate(new, NEW, host)
    assert layout.current.resolve() == old and layout.pending.exists()
    assert host.events[-1] != "resume"
    assert layout.recover(Service())


@pytest.mark.parametrize("fault", ["outside", "redirect", "changed", "wrong", "env", "stale", "no_venv"])
def test_reject_unsafe_cutover_before_drain(setup, fault):
    from scripts.release_stage import StageError
    layout, old, new, host = setup
    if fault == "outside":
        new = new.rename(layout.shared / new.name)
    elif fault == "redirect":
        actual = new.rename(layout.shared / new.name)
        new.symlink_to(actual)
    elif fault == "changed":
        (new / "code").write_text("bad")
    elif fault == "env":
        (new / ".env").symlink_to(new / "code")
    elif fault == "stale":
        (layout.state / "deployed_sha").write_text(NEW)
    elif fault == "no_venv":
        (new / ".venv/bin/wechat-agent-server").unlink()
    with pytest.raises(StageError):
        layout.activate(new, OLD if fault == "wrong" else NEW, host)
    assert host.events == []
    assert layout.current.resolve() == old


def _db(path):
    from wechat_agent.storage.db import Database
    db = Database(path)
    with db.transaction() as c:
        c.execute("INSERT INTO outbound_commands(command_id,conversation_id,kind,status,created_at,updated_at)"
                  " VALUES('a','test','text','inflight',0,0)")
    return db


def test_release_pause_defers_busy_jobs_and_does_not_clear_external_maintenance(tmp_path):
    from scripts.release_switch import Service
    from wechat_agent.core.adapter_status import pause_claims, claims_paused
    import time
    path = tmp_path / "chat.db"
    db = _db(path)
    try:
        service = Service(path, "http://127.0.0.1:1/health")
        assert not service.hold()
        with db.transaction() as c:
            c.execute("UPDATE outbound_commands SET status='sent'")
            c.execute("INSERT INTO inbox_tasks(task_id,event_id,scope_id,payload_json,status,created_at,updated_at)"
                      " VALUES('a','a','a','{}','running',?,?)", (time.time(), time.time()))
        assert not service.hold()
        with db.transaction() as c:
            c.execute("UPDATE inbox_tasks SET status='done'")
        assert service.hold()
        with db.read() as c:
            assert claims_paused(c, time.time())
            assert not claims_paused(c, time.time() + 301)
        pause_claims(db, 200)
        service.resume()
        with db.read() as c:
            assert claims_paused(c, time.time())
        assert not service.hold()
        pause_claims(db, 0)
        assert service.hold()
        service.resume()
        with db.read() as c:
            assert not claims_paused(c, time.time())
    finally:
        db.close()


def test_service_does_not_create_missing_db_or_trust_wrong_cwd(tmp_path, monkeypatch):
    from scripts.release_switch import Service
    import os
    from pathlib import Path
    import sqlite3
    path = tmp_path / "missing.db"
    service = Service(path, "http://127.0.0.1:1/health")
    with pytest.raises(sqlite3.Error):
        service.hold()
    assert not path.exists()
    monkeypatch.setattr(service, "pid", lambda: os.getpid())
    monkeypatch.setattr(service, "health_ok", lambda: True)
    monkeypatch.setattr(service, "working_dir", lambda pid: Path.cwd().resolve())
    assert not service.healthy(tmp_path, timeout=0)
    assert service.healthy(Path.cwd().resolve(), timeout=0)
    monkeypatch.setattr(service, "health_ok", lambda: False)
    assert not service.healthy(Path.cwd().resolve(), timeout=0)


def test_interrupted_release_defers_recovery_while_a_turn_is_active(setup):
    layout, old, new, host = setup
    def crash():
        raise SystemExit
    host.start = crash
    with pytest.raises(SystemExit):
        layout.activate(new, NEW, host)
    host = Service()
    host.busy = True
    assert layout.recover(host) and host.events == ["hold"]
    assert layout.pending.exists() and layout.current.resolve() == new
    host.busy = False
    assert layout.recover(host) and layout.current.resolve() == old
    assert not layout.pending.exists()


def test_recover_reuses_own_pause_but_respects_unrelated_maintenance(tmp_path):
    from scripts.release_switch import Service
    from wechat_agent.core.adapter_status import pause_claims
    path = tmp_path / "chat.db"
    db = _db(path)
    try:
        with db.transaction() as c:
            c.execute("UPDATE outbound_commands SET status='sent'")
        first = Service(path, "http://127.0.0.1:1/health")
        assert first.hold()
        next_run = Service(path, "http://127.0.0.1:1/health")
        next_run.pause = first.pause
        assert next_run.hold()
        first.resume()
        assert not first.hold()
        pause_claims(db, 300)
        assert not next_run.hold()
    finally:
        db.close()


def test_release_rejects_shared_virtual_environment_before_linking_secrets(setup):
    from scripts.release_stage import StageError
    layout, old, new, host = setup
    (new / ".venv/bin/wechat-agent-server").unlink()
    (new / ".venv/bin").rmdir()
    (new / ".venv/bin").symlink_to(old / ".venv/bin")
    with pytest.raises(StageError):
        layout.activate(new, NEW, host)
    assert not host.events and not (new / ".env").exists()


def test_activated_release_can_really_read_voice_profile_and_unbind_after_rollback(setup):
    from wechat_agent.config import AgentConfig
    from wechat_agent.core.voice_profile import load_profile
    from wechat_agent.core.voice_bindings import unbind_voice

    layout, old, new, host = setup
    assert layout.activate(new, NEW, host)
    cfg = AgentConfig(data_dir=layout.current / "data", personas_dir=layout.current / "personas")
    assert load_profile(cfg, "bound").voice == "updated"
    unbind_voice(cfg, "bound")
    assert layout.activate(old, OLD, host)
    assert load_profile(cfg, "bound").voice == cfg.voice_id
    assert (layout.shared / "personas/.voices/bound.txt").read_text() == "original"


@pytest.mark.parametrize("kind", ["legacy", "stable", "file", "missing"])
def test_voice_path_failure_blocks_cutover_before_hold(setup, kind):
    from scripts.release_stage import StageError
    layout, old, new, host = setup
    stable = layout.shared / "data/.voices"
    legacy = layout.shared / "personas/.voices"
    if kind == "legacy":
        (new / "personas/.voices").symlink_to(legacy)
    if kind in ("stable", "missing"):
        stable.rename(layout.shared / "other")
        if kind == "stable":
            stable.symlink_to(legacy)
    if kind == "file":
        (stable / "extra.txt").symlink_to(stable / "bound.txt")
    with pytest.raises(StageError, match="voice"):
        layout.activate(new, NEW, host)
    assert host.events == [] and layout.current.resolve() == old
