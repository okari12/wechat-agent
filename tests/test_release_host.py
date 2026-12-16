"""Windows desktop host. No real desktop is driven by these tests."""
import json

import pytest

from test_release_package import keys


@pytest.fixture
def install(tmp_path, monkeypatch):
    from adapters.windows_wechat import release_package as rp, release_host as rh
    from adapters.windows_wechat.delivery import build_id
    src = tmp_path / "src"
    src.mkdir()
    for name in rp.FILES:
        (src / name).write_text("version = 1")
    key, allowed = keys(tmp_path)
    root = tmp_path / ".local"
    directory = root / "updates"
    directory.mkdir(parents=True)
    (directory / "inbox").mkdir()
    (directory / "release.pub").write_bytes(allowed.read_bytes())
    old = build_id(src)
    first = rp.pack(src, key, previous="0"*16, serial=1)
    rh.initialize(root, first, old)
    (src / "adapter.py").write_text("version = 2")
    new = build_id(src)
    raw = rp.pack(src, key, previous=old, serial=2)
    path = directory / "inbox" / (new + ".json")
    path.write_bytes(raw)
    (root / "delivered_commands.json").write_text('{"delivered":["sample"]}')
    monkeypatch.setattr(rh, "check_dependencies", lambda slot: True)
    return root, old, new, path


def reply(target, action="check"):
    return {"ok": True, "protocolCompatible": True, "adapterUpdate": {"target": target, "action": action}}


def trigger(host, new):
    assert not host.on_heartbeat(reply(new))
    assert host.fields() == {"updateBuild": new, "updateState": "staged"}
    assert host.on_heartbeat(reply(new, "switch"))


def test_only_confirmed_candidate_becomes_active(install):
    from adapters.windows_wechat.release_host import Host
    root, old, new, path = install
    first = Host(root)
    assert first.slot.name == old
    assert first.local_dir == root
    assert not first.on_heartbeat({"ok": True})
    assert not first.on_heartbeat(reply(new, "switch"))
    assert first.fields()["updateState"] == "active"
    trigger(first, new)
    trial = Host(root)
    assert trial.slot.name == new and trial.trial
    assert trial.fields()["updateState"] == "trial"
    assert not trial.on_heartbeat(reply(old, "confirm")) and trial.trial
    assert not trial.on_heartbeat({**reply(new, "confirm"), "protocolCompatible": False}) and trial.trial
    assert not trial.on_heartbeat(reply(new, "confirm"))
    assert not trial.trial and trial.fields()["updateState"] == "active"
    assert Host(root).slot.name == new
    assert json.loads((root / "delivered_commands.json").read_text()) == {"delivered":["sample"]}
    assert (root / "updates/slots" / old).is_dir()


@pytest.mark.parametrize("failure", ["crash", "timeout", "corrupt", "offline"])
def test_unconfirmed_trial_restores_previous_and_never_loops(install, failure, monkeypatch):
    from adapters.windows_wechat import release_host as rh
    root, old, new, path = install
    trigger(rh.Host(root), new)
    if failure == "timeout":
        now = rh.time.time()
        monkeypatch.setattr(rh.time, "time", lambda: now + 300)
    elif failure == "corrupt":
        (root / "updates/slots" / new / "voice.py").write_text("modified")
    else:
        trial = rh.Host(root)
        if failure == "offline":
            assert not trial.on_heartbeat(reply(new, "wait"))
    restored = rh.Host(root)
    assert restored.slot.name == old
    assert restored.fields() == {"updateState": "rolled_back", "updateBuild": new}
    assert not restored.on_heartbeat(reply(new))
    assert not restored.on_heartbeat(reply(new, "switch"))
    assert rh.Host(root).slot.name == old


def test_no_install_on_missing_package_or_unverified_signal(install, monkeypatch):
    from adapters.windows_wechat import release_host as rh
    root, old, new, path = install
    host = rh.Host(root)
    assert not host.on_heartbeat(reply("../bad"))
    assert not host.on_heartbeat(reply("f"*16))
    assert host.fields()["updateState"] == "waiting"
    raw = path.read_bytes()
    path.write_bytes(b"untrusted")
    assert not host.on_heartbeat(reply(new))
    assert host.fields()["updateState"] == "invalid"
    path.write_bytes(raw)
    monkeypatch.setattr(rh, "check_dependencies", lambda slot: False)
    assert not host.on_heartbeat(reply(new))
    assert host.fields()["updateState"] == "incompatible"
    assert rh.Host(root).slot.name == old


def test_do_not_switch_if_package_changes_or_client_is_busy(install):
    from adapters.windows_wechat import release_host as rh
    root, old, new, path = install
    host = rh.Host(root)
    host.on_heartbeat(reply(new))
    assert host.fields(busy=True)["updateState"] != "staged"
    assert not host.on_heartbeat(reply(new, "switch"), busy=True)
    (root / "updates/slots" / new / "adapter.py").write_text("bad")
    assert not host.on_heartbeat(reply(new, "switch"))
    assert host.fields()["updateState"] == "invalid" and rh.Host(root).slot.name == old


def test_cannot_reinitialize_or_load_arbitrary_path(install):
    from adapters.windows_wechat import release_host as rh
    root, old, new, path = install
    with pytest.raises(FileExistsError):
        rh.initialize(root, path.read_bytes(), new)
    state = root / "updates/state.json"
    state.write_text(json.dumps(dict(active="../unexpected", serial=2)))
    with pytest.raises(ValueError):
        rh.Host(root)


def test_full_handoff_with_real_server_and_signed_artifact(install, tmp_path):
    import queue
    import threading
    from unittest.mock import Mock
    from adapters.windows_wechat.delivery import UpdateHandoff
    from adapters.windows_wechat.release_host import Host
    from wechat_agent.config import AgentConfig
    from wechat_agent.core.session import SessionRuntime
    from wechat_agent.core.adapter_status import claims_paused
    from wechat_agent.core.tools import ToolRegistry
    from wechat_agent.storage.db import Database
    import time

    root, old, new, _ = install
    cfg = AgentConfig(data_dir=tmp_path / "service")
    state = cfg.data_dir / "deploy_state"
    state.mkdir(parents=True)
    sha = "3a" * 20
    (state / "deployed_sha").write_text(sha)
    (state / "release.json").write_text(json.dumps(dict(adapter=new, active=sha, phase="active")))
    db = Database(cfg.db_path)
    service = SessionRuntime(config=cfg, db=db, registry=ToolRegistry(), provider=Mock())
    stop = threading.Event()
    incoming = queue.Queue()
    journal = Mock()
    journal.pending_receipts.return_value = []

    def beat(handoff, build):
        payload = dict(adapterVersion=build, instanceId=build, deliveryProtocol=2, wechatLogin="online",
                       pendingReceipts=0, listenerActive=True, desktopState="available", **handoff.fields())
        response = service.sync_heartbeat(startup=False, adapter=payload)
        handoff.apply(response)
        return response["adapterUpdate"]["action"]

    try:
        first = UpdateHandoff(Host(root), incoming, journal, stop)
        assert service.poll_next_outbound(0, instance_id=old) is None
        assert beat(first, old) == "check"
        incoming.put("pending")
        incoming.get()
        assert beat(first, old) != "switch"
        incoming.task_done()
        journal.pending_receipts.return_value = ["outstanding"]
        assert beat(first, old) != "switch"
        journal.pending_receipts.return_value = []
        assert beat(first, old) == "switch" and stop.is_set()
        with db.read() as c:
            assert claims_paused(c, time.time())
        stop.clear()
        trial = UpdateHandoff(Host(root), incoming, journal, stop)
        assert trial.wait_time(15) <= 3
        assert beat(trial, new) == "confirm"
        assert trial.wait_time(15) <= 3
        assert beat(trial, new) == "active" and not stop.is_set()
        assert trial.wait_time(15) == 15
        with db.read() as c:
            assert not claims_paused(c, time.time())
        assert Host(root).slot.name == new
    finally:
        db.close()


def test_supervisor_entry_does_not_expose_state_to_guest_arguments(install, monkeypatch):
    import sys
    from adapters.windows_wechat import release_host as rh
    root, old, new, _ = install
    original = list(sys.path)
    monkeypatch.setattr(sys, "path", original)
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    host = rh.Host(root)
    def guest(path, init_globals, run_name):
        assert path == str(host.slot / "adapter.py")
        assert run_name == "__main__" and sys.dont_write_bytecode
        assert sys.path[0] == str(host.slot) and init_globals["_release_host"] is host
    monkeypatch.setattr(rh.runpy, "run_path", guest)
    host.run()


def test_real_entry_loads_only_signed_slot_and_keeps_local_data(tmp_path):
    import shutil
    import subprocess
    import sys
    from pathlib import Path
    from adapters.windows_wechat import release_host as rh, release_package as rp
    from adapters.windows_wechat.delivery import build_id

    root = tmp_path / "desktop"
    local = root / ".local"
    release = tmp_path / "release"
    release.mkdir()
    (local / "updates").mkdir(parents=True)
    signing_key, trust = keys(tmp_path)
    shutil.copyfile(trust, local / "updates/release.pub")
    for path in rp.FILES:
        (release / path).write_text("version = 'approved'")
    (release / "adapter.py").write_text(
        "import delivery\n"
        "assert __name__ == '__main__'\n"
        "(_release_host.local_dir / 'probe').write_text(delivery.version)\n")
    (root / "delivery.py").write_text("version = 'legacy'")
    shutil.copyfile(Path(rh.__file__), root / "adapter.py")
    shutil.copyfile(Path(rp.__file__), root / "release_package.py")
    raw = rp.pack(release, signing_key, previous="0"*16, serial=1)
    rh.initialize(local, raw, build_id(release))
    for _ in range(2):
        subprocess.run([sys.executable, "-B", str(root / "adapter.py")], check=True, cwd=root)
        assert (local / "probe").read_text() == "approved"
        assert not (local / "updates/slots" / build_id(release) / "__pycache__").exists()


def test_late_message_declines_switch_even_if_drained_by_next_heartbeat(install):
    import queue
    import threading
    from unittest.mock import Mock
    from adapters.windows_wechat.delivery import UpdateHandoff
    from adapters.windows_wechat.release_host import Host

    root, old, new, _ = install
    inbox, stop, journal = queue.Queue(), threading.Event(), Mock()
    journal.pending_receipts.return_value = []
    handoff = UpdateHandoff(Host(root), inbox, journal, stop)
    handoff.apply(reply(new))
    assert handoff.fields()["updateState"] == "staged"
    inbox.put("late")
    inbox.get()
    handoff.apply(reply(new, "switch"))
    inbox.task_done()
    assert not stop.is_set() and Host(root).slot.name == old
    assert handoff.wait_time(15) <= 3
    assert handoff.fields()["updateDeferred"] is True
    assert handoff.fields()["updateDeferred"] is True
    handoff.apply(reply(new, "wait"))
    assert not handoff.fields().get("updateDeferred")
    assert handoff.wait_time(15) == 15
    handoff.apply(reply(new, "switch"))
    assert stop.is_set() and Host(root).slot.name == new
