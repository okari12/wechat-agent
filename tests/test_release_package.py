"""Signed desktop releases. Exercise the platform's real detached signature verifier."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest


def keys(tmp_path, name="maintainer"):
    if not shutil.which("openssl"):
        pytest.skip("OpenSSL not installed on signing host")
    key = tmp_path / name
    trusted = tmp_path / (name + ".pub")
    subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(key)], check=True)
    subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout", "-out", str(trusted)], check=True)
    return key, trusted


@pytest.fixture
def package(tmp_path):
    from adapters.windows_wechat import release_package as rp
    src = tmp_path / "source"
    src.mkdir()
    for name in rp.FILES:
        (src / name).write_bytes(b"test_version = 42\n")
    (src / "supervisor.py").write_bytes(b"excluded")
    key, allowed = keys(tmp_path)
    raw = rp.pack(src, key, previous="a"*16, serial=2)
    return src, raw, key, allowed


def test_accepts_only_matching_pinned_signature(tmp_path, package):
    from adapters.windows_wechat import release_package as rp
    from adapters.windows_wechat.delivery import build_id
    src, raw, key, allowed = package
    build = build_id(src)
    folder = tmp_path / "slots"
    slot = rp.stage(raw, folder, allowed, target=build, previous="a"*16, after=1)
    assert slot.name == build and rp.verify(slot, allowed, build)["serial"] == 2
    assert {p.name for p in slot.iterdir()} == set(rp.FILES) | {"bundle.json"}
    assert rp.stage(raw, folder, allowed, target=build, previous="a"*16, after=1) == slot
    assert not (slot / "supervisor.py").exists()
    (slot / "voice.py").write_bytes(b"modified")
    with pytest.raises(rp.InvalidRelease):
        rp.verify(slot, allowed, build)
    with pytest.raises(rp.InvalidRelease):
        rp.stage(raw, folder, allowed, target=build, previous="a"*16, after=1)


@pytest.mark.parametrize("failure", ["signature", "different_key", "extra", "missing", "payload", "wrong_build",
                                     "previous", "replay", "malformed", "oversize", "type", "unsigned_key",
                                     "missing_manifest", "bad_base64", "unsigned_version", "unsigned_protocol"])
def test_tamper_never_writes_release_or_uses_embedded_keys(tmp_path, package, failure):
    from adapters.windows_wechat import release_package as rp
    from adapters.windows_wechat.delivery import build_id
    src, raw, key, allowed = package
    data = json.loads(raw)
    target, previous, after = build_id(src), "a"*16, 1
    if failure == "signature":
        data["signature"] = "unsigned"
    elif failure == "different_key":
        _, allowed = keys(tmp_path, "unrelated")
    elif failure == "extra":
        data["files"]["../other.py"] = "dGVzdA=="
    elif failure == "missing":
        del data["files"]["managed.py"]
    elif failure == "payload":
        data["files"]["adapter.py"] = "dGVzdA=="
    elif failure == "wrong_build":
        target = "c"*16
    elif failure == "previous":
        previous = "d"*16
    elif failure == "replay":
        after = 2
    elif failure == "oversize":
        data["signature"] = "A" * (1 << 20)
    elif failure == "type":
        data = ["not a release"]
    elif failure == "unsigned_key":
        data["public_key"] = "invalid"
    elif failure == "missing_manifest":
        del data["manifest"]
    elif failure == "bad_base64":
        data["files"]["delivery.py"] = "!!!"
    elif failure == "unsigned_version":
        data["manifest"]["serial"] = 3
    elif failure == "unsigned_protocol":
        data["manifest"]["protocol"] = 3
    raw = b"{" if failure == "malformed" else json.dumps(data).encode()
    directory = tmp_path / "slots"
    with pytest.raises(rp.InvalidRelease):
        rp.stage(raw, directory, allowed, target=target, previous=previous, after=after)
    assert not directory.exists() or not list(directory.iterdir())
    assert not (tmp_path / "other.py").exists()


def test_rejects_invalid_source_symlinks_and_untrusted_side_files(tmp_path, package):
    from adapters.windows_wechat import release_package as rp
    from adapters.windows_wechat.delivery import build_id
    src, raw, key, allowed = package
    slot = rp.stage(raw, tmp_path / "slots", allowed, target=build_id(src), previous="a"*16, after=1)
    (slot / "unexpected.py").write_text("pass")
    with pytest.raises(rp.InvalidRelease):
        rp.verify(slot, allowed, build_id(src))
    (src / "adapter.py").write_bytes(b"invalid python code")
    with pytest.raises(rp.InvalidRelease):
        rp.pack(src, key, previous="b"*16, serial=25)
    (src / "adapter.py").unlink()
    (src / "adapter.py").symlink_to(src / "managed.py")
    with pytest.raises(rp.InvalidRelease):
        rp.pack(src, key, previous="b"*16, serial=25)


def test_actual_project_release_pack_matches_runtime(tmp_path):
    from adapters.windows_wechat import release_package as rp
    from adapters.windows_wechat.delivery import build_id
    src = Path(__file__).resolve().parents[1] / "adapters/windows_wechat"
    key, allowed = keys(tmp_path)
    raw = rp.pack(src, key, previous="0"*16, serial=1)
    slot = rp.stage(raw, tmp_path / "slots", allowed, target=build_id(src), previous="0"*16, after=0)
    assert build_id(slot) == build_id(src)


def test_authorized_rollback_uses_fresh_signature_over_old_source(tmp_path, package):
    from adapters.windows_wechat import release_package as rp
    from adapters.windows_wechat.delivery import build_id
    src, raw, key, allowed = package
    expected = build_id(src)
    slot = rp.stage(raw, tmp_path / "slots", allowed, target=expected, previous="a"*16, after=1)
    rollback = rp.pack(src, key, previous="b"*16, serial=4)
    assert slot == rp.stage(rollback, tmp_path / "slots", allowed,
                            target=expected, previous="b"*16, after=3)
    assert rp.verify(slot, allowed, expected)["serial"] == 4
    with pytest.raises(rp.InvalidRelease):
        rp.stage(raw, tmp_path / "slots", allowed, target=expected, previous="a"*16, after=1)
