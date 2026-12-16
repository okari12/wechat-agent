"""Commit a prepared release using a durable intent and one local directory link."""
from __future__ import annotations

from contextlib import closing
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time
from urllib.parse import urlsplit
import uuid

from scripts.release_stage import StageError, verify


def _sync(directory):
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write(path, body):
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, dir=path.parent) as handle:
        handle.write(body)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(handle.name, path)
    _sync(path.parent)


def point(link, target):
    temp = link.with_name("." + uuid.uuid4().hex)
    temp.symlink_to(target, target_is_directory=True)
    os.replace(temp, link)
    _sync(link.parent)


class Service:
    """Control only the agent. Never take ownership of another maintenance pause."""
    UNIT = "wechat-agent.service"

    def __init__(self, db_path, health_url):
        self.uri = db_path.resolve().as_uri() + "?mode=rw"
        self.url = urlsplit(health_url)
        if self.url.scheme != "http" or not self.url.hostname or self.url.path != "/health":
            raise StageError("health_endpoint")
        self.pause = None

    def preflight(self, folder):
        # Import the candidate's own resolver with the actual shared data path.
        # Constructing AgentConfig directly avoids loading any provider keys.
        probe = """
from pathlib import Path
from wechat_agent.config import AgentConfig
from wechat_agent.core.voice_profile import load_profile, SAMPLE_PERSONAS
cfg = AgentConfig(data_dir=Path.cwd() / "data", personas_dir=Path.cwd() / "personas")
for path in (cfg.data_dir / ".voices").glob("*.txt"):
    assert load_profile(cfg, path.stem).voice == path.read_text("utf-8").strip()
for name in SAMPLE_PERSONAS:
    load_profile(cfg, name)
"""
        try:
            subprocess.run([folder / ".venv/bin/python", "-I", "-B", "-c", probe],
                           cwd=folder, check=True, timeout=15, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, env={"PATH": os.defpath, "LANG": "C.UTF-8"})
        except (OSError, subprocess.SubprocessError) as exc:
            raise StageError("voice_preflight") from exc

    def hold(self):
        with closing(sqlite3.connect(self.uri, uri=True, timeout=2)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            if (db.execute("SELECT 1 FROM kv_state WHERE key='delivery:pause' AND CAST(value AS REAL)>? "
                           "AND value!=?", (now, self.pause or "")).fetchone()
                    or db.execute("SELECT 1 FROM outbound_commands WHERE status='inflight' LIMIT 1").fetchone()
                    or db.execute("SELECT 1 FROM inbox_tasks WHERE status IN ('pending','running','claimed') "
                                  "AND (job_until>? OR updated_at>?) LIMIT 1", (now, now - 300)).fetchone()):
                return False
            self.pause = str(now + 240)
            db.execute("INSERT OR REPLACE INTO kv_state(key,value,updated_at) VALUES('delivery:pause',?,?)",
                       (self.pause, now))
        return True

    def resume(self):
        if self.pause is None:
            return
        with closing(sqlite3.connect(self.uri, uri=True, timeout=2)) as db, db:
            db.execute("DELETE FROM kv_state WHERE key='delivery:pause' AND value=?", (self.pause,))
        self.pause = None

    def stop(self):
        subprocess.run(["sudo", "-n", "systemctl", "stop", self.UNIT], check=True, timeout=95)

    def start(self):
        subprocess.run(["sudo", "-n", "systemctl", "start", self.UNIT], check=True, timeout=25)

    def pid(self):
        return int(subprocess.check_output(
            ["systemctl", "show", "-p", "MainPID", "--value", self.UNIT], timeout=3))

    def working_dir(self, pid):
        return Path("/proc", str(pid), "cwd").resolve(strict=True)

    def health_ok(self):
        with closing(HTTPConnection(self.url.hostname, self.url.port, timeout=2)) as conn:
            conn.request("GET", "/health")
            response = conn.getresponse()
            return response.status == 200 and json.loads(response.read(4096)).get("ok") is True

    def healthy(self, folder, timeout=15):
        deadline = time.monotonic() + timeout
        while True:
            try:
                pid = self.pid()
                if pid > 0 and self.working_dir(pid) == folder and self.health_ok() and self.pid() == pid:
                    return True
            except (OSError, subprocess.SubprocessError, ValueError, HTTPException, AttributeError):
                pass
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.4)


class Layout:
    def __init__(self, base, shared):
        self.base = base.resolve(strict=True)
        self.shared = shared.resolve(strict=True)
        self.current = self.base / "current"
        self.state = self.shared / "data/deploy_state"
        self.pending = self.state / "activating.json"

    def attach(self, folder):
        """Mount only known persistent paths after all build gates have passed."""
        # The voice store refuses symlinked roots. The legacy inventory is an
        # offline backup only. Linking it can also resurrect a removed binding.
        legacy = folder / "personas/.voices"
        stable = self.shared / "data/.voices"
        original = self.shared / "personas/.voices"
        if (legacy.is_symlink() or legacy.exists() or stable.is_symlink()
                or (stable.exists() and not stable.is_dir())
                or (not stable.exists() and any(original.glob("*.txt")))
                or any(p.is_symlink() or not p.is_file() for p in stable.glob("*.txt"))):
            raise StageError("voice_paths")
        for name in ("data", ".env", ".venv-browser"):
            link, source = folder / name, self.shared / name
            if name in ("data", ".env") and not source.exists():
                raise StageError("missing_shared")
            if link.is_symlink():
                if not source.exists() or link.resolve() != source.resolve():
                    raise StageError("state_link")
            elif link.exists():
                raise StageError("state_collision")
            elif source.exists():
                link.symlink_to(source, target_is_directory=source.is_dir())

    def check(self, folder, sha):
        if (not re.fullmatch("[0-9a-f]{40}", sha) or folder.parent != self.base or folder.is_symlink()
                or not re.fullmatch(sha[:12] + r"-[a-z0-9_]{8}", folder.name)
                or (folder / ".venv").is_symlink() or (folder / ".venv/bin").is_symlink()
                or (folder / ".venv/bin/wechat-agent-server").is_symlink()
                or not (folder / ".venv/bin/wechat-agent-server").is_file()
                or not os.access(folder / ".venv/bin/wechat-agent-server", os.X_OK)):
            raise StageError("release_path")
        meta = verify(folder, sha)
        self.attach(folder)
        return meta

    def status(self, phase, target, **facts):
        write(self.state / "release.json", json.dumps(dict(
            phase=phase, target=target, updated_at=time.time(), **facts)))

    def _finish(self, sha):
        write(self.state / "deployed_sha", sha + "\n")
        self.pending.unlink()
        _sync(self.state)

    def _rollback(self, host, item):
        old = self.base / item["previous"]
        before, target = item["before"], item["target"]
        self.check(old, before)
        # Never restore a snapshot of the shared database. Newly accepted events survive.
        write(self.state / "failed_sha", target + "\n")
        write(self.state.parent / "auto_merge_paused.json", json.dumps(dict(
            paused=True, reason="deploy_healthcheck_failed", failed_sha=target,
            rolled_back_to=before, timestamp=time.time())))
        self.status("rolling_back", target, previous=before)
        try:
            host.stop()
            point(self.current, old)
            host.start()
            if not host.healthy(old):
                raise StageError("rollback_health")
        except Exception as exc:
            self.status("rollback_failed", target, previous=before)
            raise StageError("rollback_failed") from exc
        self.status("rolled_back", target, previous=before, active=before)
        self._finish(before)
        host.resume()

    def recover(self, host):
        if not self.pending.exists():
            return False
        item = json.loads(self.pending.read_text("utf-8"))
        if item.get("pause"):
            host.pause = item["pause"]
        if host.hold():
            self._rollback(host, item)
        return True

    def activate(self, candidate, target, host, *, reuse=None):
        if self.pending.exists() or not self.current.is_symlink():
            raise StageError("unfinished_switch")
        before = (self.state / "deployed_sha").read_text("ascii").strip()
        old = self.current.resolve(strict=True)
        self.check(old, before)
        meta = self.check(candidate, target)
        if old == candidate:
            return True
        host.preflight(candidate)
        running = target
        if reuse is not None:
            if reuse.parent != self.base:
                raise StageError("running_path")
            running = json.loads((reuse / ".release.json").read_text("utf-8"))["sha"]
            self.check(reuse, running)
        elif not host.hold():
            self.status("deferred", target, active=before)
            return False
        item = dict(previous=old.name, before=before, target=target, pause=getattr(host, "pause", None))
        try:
            write(self.pending, json.dumps(item))
        except Exception:
            if reuse is None:
                host.resume()
            raise
        try:
            self.status("switching", target, previous=before)
            point(self.base / "previous", old)
            if reuse is None:
                host.stop()
            point(self.current, candidate)
            if reuse is None:
                host.start()
            if not host.healthy(reuse or candidate):
                raise StageError("health")
        except Exception:
            self._rollback(host, item)
            return False
        self.status("active", target, active=target, previous=before, running=running,
                    tests=meta["tests"], adapter=meta["adapter"])
        (self.state / "failed_sha").unlink(missing_ok=True)
        self._finish(target)
        if reuse is None:
            host.resume()
        return True
