"""W08. The only candidate files ever touched here are in a disposable fake profile."""
import json
import time
from hashlib import sha256
from pathlib import Path

from adapters.windows_wechat.managed import CacheRetention

from .test_bridge import ROOM, scenario


def profile(tmp_path, monkeypatch):
    home = tmp_path.resolve()
    monkeypatch.setattr(Path, "home", lambda: home)
    root = home / "Documents" / "xwechat_files" / (ROOM.account + "_abcd")
    (root / "db_storage").mkdir(parents=True)
    raw = ("db_storage/message.db", "db_storage/message.db-wal", "msg/attach/source.dat",
           "msg/video/clip.mp4", "msg/file/attachment.tmp", "msg/image/full.jpg", "msg/voice/record.silk",
           "temp/unknown.video", "cache/unknown.tmp", "temp/locked.tmp", "temp/fresh.tmp")
    disposable = ("temp/old.tmp", "cache/2026-05/HttpResource/" + "b"*32)
    for name in (*raw, *disposable):
        path = root/name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(name.encode())
    return root, {name: sha256((root/name).read_bytes()).digest() for name in raw}, disposable


def enable(device):
    local = device.path.parent
    key = sha256(device.scope.account.encode()).hexdigest()
    (local/"delivery-account").write_text(key, "ascii")
    policy = local/"cache-retention.json"
    policy.write_text(json.dumps({"account": key, "days": 30}), "ascii")
    return policy


def test_idle_duplex_honors_account_and_policy_and_never_expires_chat_files(rig, tmp_path, monkeypatch):
    import os
    root, original, disposable = profile(tmp_path, monkeypatch)
    real = CacheRetention.step
    unlink = Path.unlink
    future = time.time()+31*86400
    os.utime(root/"temp/fresh.tmp", (future, future))

    def deny_locked(path, *a, **k):
        if path == root/"temp/locked.tmp":
            raise PermissionError()
        return unlink(path, *a, **k)

    monkeypatch.setattr(Path, "unlink", deny_locked)
    monkeypatch.setattr(CacheRetention, "step", lambda self, path: real(self, path, now=future))
    with scenario(rig, tmp_path) as (bridge, window, chat):
        chat.account_dir = root
        assert bridge.tick()["uploaded"] == 1
        assert not bridge.tick().get("cache")
        assert all((root/key).exists() for key in disposable)
        enable(bridge.device)
        chat.account = "another"
        assert bridge.tick()["read"] == "wrong_account"
        chat.account = ROOM.account
        window.edit = "draft"
        assert not bridge.tick().get("cache")
        window.edit = ""
        assert all((root/key).exists() for key in disposable)
        stats = bridge.tick()["cache"]
        assert stats["removed"] == 2 and stats["errors"] == 1 and str(root) not in str(stats)
        assert all(not (root/key).exists() for key in disposable)
        assert {key: sha256((root/key).read_bytes()).digest() for key in original} == original
        assert not bridge.tick().get("cache")
        bridge.close()


def test_retention_yields_to_media_and_never_breaks_the_device_loop(rig, tmp_path, monkeypatch):
    calls = []

    def broken(*a, **kw):
        calls.append(1)
        raise OSError("a private path")

    monkeypatch.setattr(CacheRetention, "step", broken)
    with scenario(rig, tmp_path) as (bridge, _window, chat):
        chat.account_dir = tmp_path
        enable(bridge.device)
        assert bridge.tick()["uploaded"] == 1 and not calls
        bridge.device.db.execute("INSERT INTO media_uploads VALUES(?,?,?,0)", (bridge.device.binding, "test", "p"))
        monkeypatch.setattr(bridge.media, "advance", lambda: None)
        assert not bridge.tick().get("cache") and not calls
        bridge.device.db.execute("DELETE FROM media_uploads")
        result = bridge.tick()
        assert len(calls) == 1 and result["read"] == "ok" and result["cache"] == {"errors": 1}
        assert "private" not in str(result)
        bridge.close()


def test_receive_only_never_runs_cache_maintenance(rig, tmp_path, monkeypatch):
    root, _, _ = profile(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(CacheRetention, "step", lambda *args: calls.append(1))
    with scenario(rig, tmp_path, send=False) as (bridge, _window, chat):
        chat.account_dir = root
        enable(bridge.device)
        bridge.tick()
        bridge.tick()
        assert not calls
        bridge.close()
