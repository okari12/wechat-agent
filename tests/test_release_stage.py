"""Exercise release isolation without connecting to a provider or touching a host service."""
import io
import json
from pathlib import Path
import stat
import subprocess
import tarfile

import pytest


SHA = "1a" * 20


def source(root, extra=""):
    bundle = root / "source.tar"
    files = ["pyproject.toml", "scripts/privacy_check.py", "wechat_agent/__init__.py",
             "adapters/windows_wechat/adapter.py", "adapters/windows_wechat/delivery.py",
             "adapters/windows_wechat/voice.py", "adapters/windows_wechat/managed.py",
             "skills/main.md", "personas/default.md", ".env.example"]
    with tarfile.open(bundle, "w") as archive:
        for name in files + ([extra] if extra else []):
            member = tarfile.TarInfo(name)
            if name == "secret-link":
                member.type = tarfile.SYMTYPE
                member.linkname = "../live"
            else:
                member.size = len(name)
            archive.addfile(member, io.BytesIO(name.encode()))
    return bundle


@pytest.mark.parametrize("path", ["../live", ".env", "data/users", "personas/.voices/binding",
                                  ".venv/bin/python", ".venv-browser/x", "secret-link", ".git/HEAD"])
def test_rejects_writable_or_external_sources(tmp_path, path):
    from scripts import release_stage as stage
    dest = tmp_path / "candidate"
    dest.mkdir()
    live = tmp_path / "live"
    live.write_text("current")
    with pytest.raises(stage.StageError):
        with source(tmp_path, path).open("rb") as stream:
            stage.unpack(stream, dest)
    assert live.read_text() == "current" and not (dest / path).is_symlink()


@pytest.mark.parametrize("broken", ["privacy", "dependencies", "project", "pip_check", "tests", "probe", ""])
def test_gates_are_fail_closed_and_never_run_in_live(tmp_path, monkeypatch, broken):
    from scripts import release_stage as stage
    repo = tmp_path / "repo"
    repo.mkdir()
    wheelhouse = tmp_path / "wheels"
    wheelhouse.mkdir()
    (wheelhouse / "requirements.lock").write_text("demo==1 --hash=sha256:" + "8" * 64 + "\n")
    releases = tmp_path / "releases"
    releases.mkdir()
    live = releases / "untouched"
    live.mkdir()
    (live / ".env").write_text("sensitive")
    events = []
    roots = set()
    monkeypatch.setenv("AGENT_DATA_DIR", "sensitive")
    monkeypatch.setenv("PYTHONPATH", "sensitive")
    monkeypatch.setenv("WECHAT_AGENT_TOKEN", "sensitive")

    def export(repo, revision, dest):
        assert revision == SHA
        with source(tmp_path).open("rb") as stream:
            return stage.unpack(stream, dest)

    def step(name, root, argv):
        assert root != live and root.parent == releases and not (root / ".env").exists()
        assert (live / ".env").read_text() == "sensitive"
        assert "sensitive" not in str(stage.environment(root))
        roots.add(root)
        events.append(name)
        if name in ("dependencies", "project", "pip_check", "tests", "probe"):
            assert Path(argv[0]) == root / ".venv/bin/python"
        if name in ("dependencies", "project"):
            assert "--no-index" in argv
        if name == "dependencies":
            assert "--require-hashes" in argv
        if name == "project":
            assert "--no-build-isolation" in argv
        if name == broken:
            raise stage.StageError(name)
        return "20 passed, 3 skipped in 0.16s" if name == "tests" else ""

    monkeypatch.setattr(stage, "export", export)
    monkeypatch.setattr(stage, "step", step)
    if broken:
        with pytest.raises(stage.StageError, match=broken):
            stage.prepare(repo, SHA, releases, wheelhouse)
        assert events[-1] == broken
        assert list(releases.iterdir()) == [live]
    else:
        candidate = stage.prepare(repo, SHA, releases, wheelhouse)
        assert roots == {candidate}
        info = json.loads((candidate / ".release.json").read_text())
        assert info["sha"] == SHA and info["tests"].startswith("20 passed")
        assert events == ["privacy", "venv", "dependencies", "project", "pip_check", "tests", "probe"]
        assert not (candidate / "data").exists()
        assert (candidate / ".env.example").is_file()
        assert stat.S_IMODE(candidate.stat().st_mode) == 0o700
        assert stage.verify(candidate, SHA)["sha"] == SHA
        (candidate / "skills/main.md").write_text("tampered")
        with pytest.raises(stage.StageError):
            stage.verify(candidate, SHA)
    assert (live / ".env").read_text() == "sensitive"


def test_export_uses_exact_git_tree_and_rejects_symbolic_revisions(tmp_path):
    from scripts import release_stage as stage
    repo, dest = tmp_path / "repo", tmp_path / "dest"
    repo.mkdir()
    dest.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    git("init", "-q")
    (repo / "source").write_text("first")
    git("add", "source")
    git("-c", "user.name=test", "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false",
        "commit", "-qm", "first")
    rev = git("rev-parse", "HEAD")
    (repo / "source").write_text("second")
    (repo / ".env").write_text("sensitive")
    for bad in ("HEAD", "../other", "-a", rev[:8], "b" * 40):
        with pytest.raises(stage.StageError):
            stage.export(repo, bad, dest)
    stage.export(repo, rev, dest)
    assert (dest / "source").read_text() == "first"
    assert not (dest / ".env").exists()


@pytest.mark.parametrize("bad", ["", "package", "http://example.invalid/bad.whl", "--index-url bad",
                                  "demo==1 --hash=sha256:123", "demo @ file:///tmp/bad"])
def test_rejects_unpinned_or_external_dependencies(tmp_path, bad):
    from scripts import release_stage as stage
    lock = tmp_path / "requirements.lock"
    lock.write_text(bad + "\n")
    with pytest.raises(stage.StageError, match="lock"):
        stage.check_lock(lock)


def test_subprocess_output_is_private_and_time_is_bounded(tmp_path, monkeypatch):
    from scripts import release_stage as stage
    import sys
    with pytest.raises(stage.StageError, match="^tests$"):
        stage.step("tests", tmp_path, [sys.executable, "-c", "raise RuntimeError('sensitive')"])
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("test", kwargs["timeout"])
    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(stage.StageError, match="^probe$"):
        stage.step("probe", tmp_path, ["test"])
