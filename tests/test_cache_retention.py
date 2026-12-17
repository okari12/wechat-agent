"""Only derived files under a verified, opted-in WeChat profile may expire."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from adapters.windows_wechat.managed import CacheRetention

DAY = 86400
HEX = "a" * 32
USER = "test-account"
ID = hashlib.sha256(USER.encode()).hexdigest()
MESSAGE = f"cache/2026-05/Message/{HEX}"


def put(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"keep")
    return path


@pytest.fixture
def profile(tmp_path, monkeypatch):
    home = tmp_path.resolve()
    monkeypatch.setattr(Path, "home", lambda: home)
    root = home / "Documents" / "xwechat_files" / (USER + "_abcd")
    (root / "db_storage").mkdir(parents=True)
    local = home / "bridge"
    local.mkdir()
    (local / "delivery-account").write_text(ID)
    (local / "cache-retention.json").write_text(json.dumps({"days": 30, "account": ID}))
    return root, local


def sweep(root, local, days=31, dry_run=False):
    clean = CacheRetention(local, USER)
    now = time.time() + days * DAY
    for _ in range(80):
        result = clean.step(root, now=now, dry_run=dry_run)
        if result is not None:
            return result
    pytest.fail("no completed sweep")


def test_only_old_previews_and_disposable_files(profile):
    root, local = profile
    stale = [put(root / p) for p in (
        MESSAGE + f"/Bubble/{HEX}_b.dat", MESSAGE + "/Bubble/1234_1797451234_b.dat",
        MESSAGE + "/Thumb/1234_1797451234_thumb.jpg",
        f"cache/2026-05/Emoticon/aa/{HEX}", f"cache/2026-05/HttpResource/{HEX}",
        f"temp/head_image/{HEX}", "temp/token.tmp", "temp/scratch.temp",
    )]
    protected = [put(root / p) for p in (
        "db_storage/msg.db", "db_storage/session.db-wal", "msg/attach/letter.dat", "msg/video/abc.mp4",
        "msg/file/archive.zip", "msg/voice/audio.silk", "msg/image/picture.jpg", "msg/file/shared.tmp",
        "cache/2026-05/HttpResource/unknown", "cache/other/hidden.tmp", "temp/document.pdf",
        "temp/voice.silk", "temp/notes.db.tmp", "temp/movie.mp4", "temp/misc/file.tmp",
        MESSAGE + "/Bubble/unknown.dat", MESSAGE + "/Thumb/saved.jpg", "cache/2026-05/msg/unexpected.tmp",
    )]
    other = put(root.with_name("someone_abcd") / "temp" / "other.tmp")
    recent = put(root / "temp/new.tmp")
    future = time.time() + 2 * DAY
    os.utime(recent, (future, future))
    assert sweep(root, local, days=29)["removed"] == 0
    probe = sweep(root, local, dry_run=True)
    assert probe["eligible"] == len(stale) and not probe["removed"]
    assert all(p.exists() for p in stale)
    result = sweep(root, local)
    assert result["removed"] == len(stale) and result["bytes"] == 4 * len(stale)
    assert all(not p.exists() for p in stale)
    assert all(p.read_bytes() == b"keep" for p in [*protected, recent, other])
    assert root.name not in str(result) and str(root.parent) not in str(result)


@pytest.mark.parametrize("invalid", ["policy", "bad_json", "days", "marker", "user", "db", "path", "alternate"])
def test_opt_in_and_single_account_fail_closed(profile, invalid):
    root, local = profile
    policy = local / "cache-retention.json"
    if invalid == "policy":
        policy.unlink()
    elif invalid == "bad_json":
        policy.write_text("{")
    elif invalid == "days":
        policy.write_text(json.dumps({"days": 1, "account": ID}))
    elif invalid == "marker":
        (local / "delivery-account").write_text("bad")
    elif invalid == "user":
        policy.write_text(json.dumps({"days": 30, "account": "someone"}))
    elif invalid == "db":
        (root / "db_storage").rmdir()
    elif invalid == "path":
        root = local / root.name
        (root / "db_storage").mkdir(parents=True)
    elif invalid == "alternate":
        root = root.with_name(USER + "_other_abcd")
        (root / "db_storage").mkdir(parents=True)
    stale = put(root / "temp/token.tmp")
    CacheRetention(local, USER).step(root, now=time.time() + 31 * DAY)
    assert stale.read_bytes() == b"keep"


def test_hard_links_and_redirects_cannot_reach_chat_files(profile):
    root, local = profile
    data = put(root / "msg/attach/stored.tmp")
    (root / "temp").mkdir()
    os.link(data, root / "temp/same.tmp")
    other = put(root / f"msg/attach/{HEX}")
    link = root / "temp/head_image"
    if os.name == "nt":
        subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(link), str(data.parent)], check=True)
    else:
        link.symlink_to(data.parent, target_is_directory=True)
        (root / "temp/file.tmp").symlink_to(data)
    try:
        assert not sweep(root, local)["removed"]
        assert data.exists() and other.exists() and (root / "temp/same.tmp").exists()
    finally:
        if os.name == "nt":
            link.rmdir()


def test_bounded_scan_rechecks_policy_on_each_heartbeat(profile):
    root, local = profile
    files = [put(root / "temp" / f"item{i}.tmp") for i in range(12)]
    clean = CacheRetention(local, USER)
    now = time.time() + 31 * DAY
    assert clean.step(root, now=now, limit=3) is None
    remaining = sum(p.exists() for p in files)
    assert remaining >= 9
    (local / "cache-retention.json").unlink()
    clean.step(root, now=now + 20)
    assert sum(p.exists() for p in files) == remaining


def test_unavailable_file_does_not_abort_heartbeat(profile, monkeypatch):
    root, local = profile
    locked = put(root / "temp/locked.tmp")
    disposable = put(root / "temp/disposable.tmp")
    original = Path.unlink

    def deny_one(path, *args, **kwargs):
        if path == locked:
            raise PermissionError("locked")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", deny_one)
    status = sweep(root, local)
    assert status["removed"] == status["errors"] == 1
    assert locked.exists() and not disposable.exists()


def test_scan_never_treats_a_recently_read_file_as_expired(profile):
    root, local = profile
    active = put(root / "temp/accessed.tmp")
    now = time.time() + 31 * DAY
    os.utime(active, (now - 28 * DAY, now - 31 * DAY))
    assert not sweep(root, local)["removed"]
    assert active.is_file()


def test_completed_check_waits_until_next_day(profile):
    root, local = profile
    clean = CacheRetention(local, USER)
    now = time.time() + 31 * DAY
    put(root / "temp/file.tmp")
    assert clean.step(root, now=now)["removed"] == 1
    sample = put(root / "temp/more.tmp")
    assert clean.step(root, now=now + 1) is None and sample.exists()
    assert clean.step(root, now=now + DAY)["removed"] == 1
