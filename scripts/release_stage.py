"""Build and test a Linux release with a private venv and a pinned offline wheelhouse."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

_SHARED = {"data", ".env", ".venv-browser", "personas/.voices"}
_RESERVED = _SHARED | {".git", ".venv", ".release.json", ".build-home"}
ADAPTER = ("adapter.py", "delivery.py", "voice.py", "managed.py")


class StageError(RuntimeError):
    """Only a short operation name may be shown in deployment status."""


def unpack(stream, root):
    files = {}
    with tarfile.open(fileobj=stream, mode="r|*") as archive:
        for entry in archive:
            name = PurePosixPath(entry.name)
            if (not name.parts or name.is_absolute() or ".." in name.parts or "\\" in entry.name
                    or any(str(path) in _RESERVED for path in (name, *name.parents))
                    or (name.name.startswith(".env") and str(name) != ".env.example")
                    or not (entry.isdir() or entry.isfile())):
                raise StageError("unsafe_tree")
            dest = root / name
            if entry.isdir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(entry) as src, dest.open("xb") as out:
                shutil.copyfileobj(src, out)
            dest.chmod(0o755 if entry.mode & 0o111 else 0o644)
            files[str(name)] = hashlib.sha256(dest.read_bytes()).hexdigest()
    return files


def export(repo, revision, dest):
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise StageError("revision")
    with tempfile.TemporaryFile() as tmp:
        proc = subprocess.run(["git", "-C", str(repo), "archive", "--format=tar", revision],
                              stdout=tmp, stderr=subprocess.DEVNULL, timeout=60)
        if proc.returncode:
            raise StageError("archive")
        tmp.seek(0)
        return unpack(tmp, dest)


def environment(root):
    # No runtime paths, proxy credentials, user-site packages or provider secrets.
    return {"PATH": os.defpath, "HOME": str(root / ".build-home"), "LANG": "C.UTF-8",
            "PIP_CONFIG_FILE": os.devnull, "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "PIP_NO_INDEX": "1", "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1"}


def step(name, root, argv):
    try:
        with tempfile.TemporaryFile() as output:
            result = subprocess.run(argv, cwd=root, env=environment(root), stdout=output,
                                    stderr=subprocess.STDOUT, timeout=600 if name == "tests" else 180)
            if result.returncode:
                raise StageError(name)
            output.seek(max(0, output.tell() - 512))
            return output.read().decode("utf-8", "replace").strip().split("\n")[-1]
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StageError(name) from exc


def _fingerprint(root):
    files = {}
    for base, dirs, names in os.walk(root):
        here = Path(base)
        for item in list(dirs) + names:
            path = here / item
            key = path.relative_to(root).as_posix()
            if (key in _RESERVED or key == "wechat_agent.egg-info" or item == "__pycache__"
                    or item.endswith(".pyc")):
                if item in dirs:
                    dirs.remove(item)
                continue
            if path.is_symlink():
                raise StageError("unexpected_link")
            if item in names:
                files[key] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def _digest(files):
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def verify(root, revision):
    try:
        meta = json.loads((root / ".release.json").read_text("utf-8"))
        if meta["sha"] == revision and meta["tree"] == _digest(_fingerprint(root)):
            return meta
    except (ValueError, KeyError, TypeError, OSError):
        pass
    raise StageError("verify")


def check_lock(path):
    """Accept pinned package names and digests, no pip options, nested files, URLs or paths."""
    try:
        body = path.read_bytes()
        lines = body.decode("ascii").splitlines()
    except (OSError, ValueError) as exc:
        raise StageError("missing_lock") from exc
    rule = re.compile(r"[a-zA-Z0-9][A-Za-z0-9_.-]*==[a-zA-Z0-9][A-Za-z0-9.+!_-]* --hash=sha256:[a-f0-9]{64}")
    if path.is_symlink() or not lines or any(not rule.fullmatch(line) for line in lines):
        raise StageError("invalid_lock")
    return hashlib.sha256(body).hexdigest()


def prepare(repo, revision, releases, wheelhouse):
    """Only return a candidate after all gates pass. Never touch the active link."""
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise StageError("revision")
    releases, wheelhouse = releases.resolve(), wheelhouse.resolve()
    lock = wheelhouse / "requirements.lock"
    lock_hash = check_lock(lock)
    dest = Path(tempfile.mkdtemp(prefix=revision[:12] + "-", dir=releases))
    py = dest / ".venv/bin/python"
    pip = [py, "-I", "-m", "pip"]
    try:
        files = export(repo, revision, dest)
        if files != _fingerprint(dest):
            raise StageError("export_tree")
        step("privacy", dest, [sys.executable, "-I", "scripts/privacy_check.py", "--repo", str(dest)])
        step("venv", dest, [sys.executable, "-I", "-m", "venv", ".venv"])
        step("dependencies", dest, [*pip, "install", "--no-index", "--find-links", str(wheelhouse),
                                    "--require-hashes", "-r", str(lock)])
        step("project", dest, [*pip, "install", "--no-index", "--no-build-isolation", "-e", ".[dev,wordcloud]"])
        step("pip_check", dest, [*pip, "check"])
        summary = step("tests", dest, [py, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"])
        step("probe", dest, [py, "-I", "-B", "-c",
             "from pathlib import Path; import wechat_agent, wordcloud, jieba, httpx; "
             "from wechat_agent.gateway.http_server import main; "
             "assert Path(wechat_agent.__file__).resolve().parent.parent == Path.cwd(); "
             "assert Path('.venv/bin/wechat-agent-server').is_file()"])
        if not re.fullmatch(r"\d+ passed[^\n]{0,120}", summary):
            raise StageError("test_summary")
        versions = [files[f"adapters/windows_wechat/{name}"] for name in ADAPTER]
        meta = dict(sha=revision, tests=summary, tree=_digest(files),
                    adapter=hashlib.sha256(bytes.fromhex("".join(versions))).hexdigest()[:16],
                    lock=lock_hash)
        if check_lock(lock) != lock_hash:
            raise StageError("changed_lock")
        (dest / ".release.json").write_text(json.dumps(meta, sort_keys=True), "utf-8")
        verify(dest, revision)
        if any((dest / name).exists() or (dest / name).is_symlink() for name in _SHARED):
            raise StageError("unexpected_state")
        return dest
    except BaseException:
        shutil.rmtree(dest)
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("repo", "releases", "wheelhouse"):
        parser.add_argument("--" + flag, type=Path, required=True)
    parser.add_argument("--revision", required=True)
    args = parser.parse_args()
    try:
        print(prepare(args.repo, args.revision, args.releases, args.wheelhouse))
    except StageError as error:
        parser.error(str(error))
