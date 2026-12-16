"""One pass of the existing Linux deploy service. Never start a second scheduler."""
from __future__ import annotations

import argparse
from contextlib import closing
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.release_stage import StageError, check_lock, prepare, verify
from scripts.release_switch import Layout, Service, write


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], timeout=75,
                                   text=True, stderr=subprocess.DEVNULL).strip()


def target_sha(repo):
    git(repo, "fetch", "--quiet", "--no-tags", "origin", "refs/heads/main:refs/remotes/origin/main")
    revision = git(repo, "rev-parse", "--verify", "refs/remotes/origin/main^{commit}")
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise StageError("revision")
    return revision


def diff(repo, before, target):
    git(repo, "merge-base", "--is-ancestor", before, target)
    return git(repo, "diff", "--no-renames", "--name-only", "-z", before, target).rstrip("\0").split("\0")


def runtime_change(paths):
    return any(not (p.startswith(("docs/", "tests/", "scripts/console/", "adapters/windows_wechat/"))
                    or p in {"README.md", "LICENSE"}) for p in paths)


def _read(path):
    try:
        return path.read_text("ascii").strip()
    except FileNotFoundError:
        return ""


def _build(layout, repo, target):
    wheelhouse = layout.base / "wheels"
    lock = check_lock(wheelhouse / "requirements.lock")
    cache = layout.state / "candidate.json"
    saved = json.loads(_read(cache) or "{}")
    if saved.get("sha") == target and saved.get("lock") == lock:
        candidate = layout.base / saved["folder"]
        if layout.check(candidate, target)["lock"] != lock:
            raise StageError("candidate_lock")
        return candidate
    candidate = prepare(repo, target, layout.base, wheelhouse)
    if verify(candidate, target)["lock"] != lock:
        raise StageError("candidate_lock")
    write(cache, json.dumps(dict(sha=target, folder=candidate.name, lock=lock)))
    return candidate


def prune(layout, *, running, keep=3):
    """Reclaim only older matching release trees. Unknown or locally changed trees stay."""
    if layout.pending.exists() or not running or running.parent != layout.base:
        return
    retained = {running, layout.current.resolve(), (layout.base / "previous").resolve()}
    releases = []
    for folder in layout.base.iterdir():
        if (not re.fullmatch(r"[a-f0-9]{12}-[a-z0-9_]{8}", folder.name) or not folder.is_dir()
                or folder.is_symlink() or folder in retained):
            continue
        releases.append(folder)
    for folder in sorted(releases, key=lambda p: p.stat().st_mtime, reverse=True)[keep:]:
        try:
            meta = json.loads((folder / ".release.json").read_text("utf-8"))
            layout.check(folder, meta["sha"])
        except (OSError, KeyError, TypeError, ValueError, StageError):
            continue
        shutil.rmtree(folder)


def run(layout, repo, host, *, retry=False):
    if layout.recover(host):
        return "recovery_pending" if layout.pending.exists() else "rolled_back"
    before = _read(layout.state / "deployed_sha")
    if not re.fullmatch("[0-9a-f]{40}", before):
        raise StageError("unknown_active")
    target = target_sha(repo)
    if target == before:
        return "unchanged"
    failed = layout.state / "failed_sha"
    if not retry and target == _read(failed):
        return "blocked"
    paths = diff(repo, before, target)
    layout.status("building", target, active=before)
    try:
        candidate = _build(layout, repo, target)
    except (StageError, ValueError, OSError, KeyError, TypeError) as exc:
        reason = str(exc) if isinstance(exc, StageError) else "build_error"
        layout.status("rejected", target, active=before, reason=reason)
        write(failed, target + "\n")
        return "rejected"
    if target_sha(repo) != target:
        layout.status("superseded", target, active=before)
        return "superseded"
    reuse = None
    if not runtime_change(paths):
        live = host.working_dir(host.pid())
        if live.parent == layout.base and host.healthy(live, timeout=0):
            current_lock = verify(layout.current.resolve(), before)["lock"]
            if current_lock == verify(candidate, target)["lock"]:
                reuse = live
    try:
        activated = layout.activate(candidate, target, host, reuse=reuse)
    except StageError as exc:
        if layout.pending.exists():
            raise
        layout.status("rejected", target, active=before, reason=str(exc))
        write(failed, target + "\n")
        return "rejected"
    if not activated:
        return "rolled_back" if _read(failed) == target else "deferred"
    (layout.state / "candidate.json").unlink(missing_ok=True)
    try:
        prune(layout, running=host.working_dir(host.pid()))
    except OSError:
        print("retention_deferred")
    return "active"


def receipt(cfg, layout, repo, result):
    """Preserve the original opt-in deploy receipt. Only the gateway chooses its recipient."""
    if result not in ("active", "rolled_back", "rejected") or not cfg.agent_token or not cfg.admin_user_id:
        return
    try:
        info = json.loads((layout.state / "release.json").read_text("utf8"))
        target = info["target"]
        if not re.fullmatch("[a-f0-9]{40}", target):
            return
        if result == "active":
            current = layout.current.resolve()
            prior = layout.base / "previous" / ".release.json"
            changed = json.loads(prior.read_text("utf8"))["adapter"] != info["adapter"]
            try:
                msg = subprocess.check_output([
                    current / ".venv/bin/python", "-I", current / "scripts/summarize_deploy.py",
                    "--repo", repo, "--prev", info["previous"], "--new", target,
                    "--env-file", layout.shared / ".env", "--test-summary", info["tests"],
                    *(["--adapter-changed"] if changed else []),
                ], text=True, timeout=40, stderr=subprocess.DEVNULL).strip()
            except (OSError, subprocess.SubprocessError):
                msg = f"服务已更新至 {target[:7]}，健康检查通过。"
        elif result == "rejected":
            msg = f"候选版本 {target[:7]} 检查未通过，保留原版本。"
        else:
            msg = f"版本 {target[:7]} 切换未完成，已恢复原版本。"
        with closing(HTTPConnection(cfg.host, cfg.port, timeout=8)) as conn:
            conn.request("POST", "/wechat/agent/admin/notify", json.dumps({"text": msg}).encode(),
                         {"Authorization": "Bearer " + cfg.agent_token, "Content-Type": "application/json"})
            if conn.getresponse().status != 200:
                print("receipt_not_confirmed")
    except (OSError, HTTPException, KeyError, TypeError, ValueError):
        print("receipt_not_confirmed")


def main(argv=None):
    import fcntl
    from wechat_agent.config import AgentConfig

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("shared", "repo", "releases"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--retry", action="store_true", help="Retry the same rejected revision after repair")
    parser.add_argument("--notify-admin", action="store_true", help="Keep existing private admin receipts")
    args = parser.parse_args(argv)
    os.umask(0o077)
    layout = Layout(args.releases, args.shared)
    with (layout.base / "deploy.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        cfg = AgentConfig.from_env(layout.shared / ".env")
        db = layout.shared / "data" / cfg.db_path.name
        if not (layout.current / cfg.db_path).samefile(db):
            raise StageError("database_path")
        host = Service(db, f"http://{cfg.host}:{cfg.port}/health")
        result = run(layout, args.repo.resolve(), host, retry=args.retry)
        print(result, flush=True)
        if args.notify_admin:
            receipt(cfg, layout, args.repo.resolve(), result)
        return int(result in ("rejected", "rolled_back"))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, StageError, subprocess.SubprocessError) as exc:
        print(str(exc) if isinstance(exc, StageError) else type(exc).__name__, file=sys.stderr)
        raise SystemExit(1)
