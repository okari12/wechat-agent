"""Offline Windows release bundles. The desktop pins the operator key outside the bundle."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile

FILES = ("adapter.py", "delivery.py", "voice.py", "managed.py")
MAX_BYTES = 1 << 20
DOMAIN = "wechat-agent/windows-v1"


class InvalidRelease(ValueError):
    pass


def _check(ok):
    if not ok:
        raise InvalidRelease("Invalid adapter release")


def _build(files):
    return hashlib.sha256(b"".join(hashlib.sha256(files[f]).digest() for f in FILES)).hexdigest()[:16]


def _id(text):
    return isinstance(text, str) and bool(re.fullmatch("[a-f0-9]{16}", text))


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def _plain(path):
    return not path.is_symlink() and not getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT


def read(path):
    _check(_plain(path) and path.is_file() and 0 < path.stat().st_size <= MAX_BYTES)
    with path.open("rb") as fp:
        raw = fp.read(MAX_BYTES + 1)
    _check(len(raw) <= MAX_BYTES)
    return raw


def _message(meta):
    return DOMAIN.encode("ascii") + b"\0" + _canonical(meta)


def _openssl(key, message, signature=None):
    """Detached Ed25519 on the release workstation. Never put key data on argv."""
    with tempfile.TemporaryDirectory() as tmp:
        payload = Path(tmp) / "manifest"
        payload.write_bytes(message)
        args = ["openssl", "pkeyutl", "-rawin", "-in", str(payload), "-inkey", str(key)]
        if signature is None:
            args += ["-sign"]
        else:
            proof = Path(tmp) / "signature"
            proof.write_bytes(signature)
            args += ["-verify", "-pubin", "-sigfile", str(proof)]
        try:
            result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise InvalidRelease("OpenSSL unavailable") from exc
        _check(result.returncode == 0)
        return result.stdout


def _verify_native(allowed, message, signature):
    """Verify in-process on Windows. No shell, interactive prompt or unsigned fallback."""
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
    except ImportError as exc:
        raise InvalidRelease("Ed25519 support required") from exc
    try:
        key = load_pem_public_key(read(allowed))
        _check(isinstance(key, Ed25519PublicKey))
        key.verify(signature, message)
    except InvalidSignature as exc:
        raise InvalidRelease("Signature mismatch") from exc


def _validate(files):
    _check(set(files) == set(FILES))
    for name, data in files.items():
        try:
            compile(data, name, "exec", dont_inherit=True)
        except (SyntaxError, ValueError, RecursionError) as exc:
            raise InvalidRelease("Invalid source") from exc


def pack(source, key, *, previous, serial):
    _check(_id(previous) and type(serial) is int and 0 < serial < 2**53)
    files = {name: read(source / name) for name in FILES}
    _validate(files)
    meta = dict(schema=1, protocol=2, previous=previous, serial=serial, build=_build(files),
                hashes={name: hashlib.sha256(data).hexdigest() for name, data in files.items()})
    proof = _openssl(key, _message(meta))
    _check(len(proof) == 64)
    signature = base64.b64encode(proof).decode("ascii")
    raw = _canonical(dict(manifest=meta, signature=signature,
                          files={k: base64.b64encode(v).decode("ascii") for k, v in files.items()}))
    _check(len(raw) <= MAX_BYTES)
    return raw


def _decode(raw, allowed, target):
    try:
        _check(_id(target) and len(raw) <= MAX_BYTES)
        bundle = json.loads(raw)
        _check(isinstance(bundle, dict) and set(bundle) == {"manifest", "signature", "files"})
        meta = bundle["manifest"]
        _check(isinstance(meta, dict) and set(meta) == {"schema", "protocol", "previous", "serial", "build", "hashes"})
        _check(meta["schema"] == 1 and meta["protocol"] == 2 and meta["build"] == target)
        _check(_id(meta["previous"]) and type(meta["serial"]) is int and 0 < meta["serial"] < 2**53)
        _check(isinstance(bundle["files"], dict) and set(bundle["files"]) == set(FILES))
        signature = base64.b64decode(bundle["signature"], validate=True)
        _check(len(signature) == 64 and _plain(allowed))
        if os.name == "nt":
            _verify_native(allowed, _message(meta), signature)
        else:
            _openssl(allowed, _message(meta), signature)
        files = {name: base64.b64decode(bundle["files"][name], validate=True) for name in FILES}
        _check(meta["hashes"] == {k: hashlib.sha256(v).hexdigest() for k, v in files.items()})
        _check(_build(files) == target)
        _validate(files)
        return meta, files
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        raise InvalidRelease("Untrusted adapter bundle") from exc


def verify(slot, allowed, target):
    _check(slot.name == target and _plain(slot) and slot.is_dir())
    _check({p.name for p in slot.iterdir()} == set(FILES) | {"bundle.json"})
    meta, files = _decode(read(slot / "bundle.json"), allowed, target)
    _check(all(read(slot / name) == files[name] for name in FILES))
    return meta


def stage(raw, directory, allowed, *, target, previous, after):
    meta, files = _decode(raw, allowed, target)
    _check(previous == meta["previous"] and meta["serial"] > after)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check(_plain(directory))
    slot = directory / target
    if not slot.exists():
        tmp = Path(tempfile.mkdtemp(dir=directory))
        try:
            for name, data in files.items():
                (tmp / name).write_bytes(data)
            (tmp / "bundle.json").write_bytes(raw)
            tmp.rename(slot)
        finally:
            if tmp.exists():
                shutil.rmtree(tmp)
    prior = verify(slot, allowed, target)
    if prior != meta:
        # Returning to a known code revision still requires a new, forward-only
        # authorization. Replace only the envelope, never the executable files.
        _check(prior["hashes"] == meta["hashes"] and target != previous and meta["serial"] > prior["serial"])
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
            tmp.write(raw)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, slot / "bundle.json")
        _check(verify(slot, allowed, target) == meta)
    return slot


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--signing-key", type=Path, required=True)
    p.add_argument("--previous", required=True)
    p.add_argument("--serial", type=int, required=True)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    package = pack(Path(__file__).resolve().parent, args.signing_key, previous=args.previous, serial=args.serial)
    with args.output.open("xb") as stream:
        stream.write(package)
    print(json.loads(package)["manifest"]["build"])
