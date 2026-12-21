"""Bounded local Docker CLI port. Model code is never run by the host interpreter."""
from __future__ import annotations

import ast
import base64
import json
import os
import selectors
import shutil
import stat
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..contracts import Rejected, encode, identity
from ..documents import formats
from .backend import _GUEST_ERRORS, Result

IMAGE = "wechat-v3-workspace:1"
USER = "65532:65532"
MAX_REPLY = (formats.MAX_BATCH * 4 // 3) + 65536
DESCRIPTION = ("隔离 Python 支持 pandas、matplotlib、Pillow、pypdf、openpyxl、python-docx、ffmpeg。"
               "inputs 中的文件为 /work/in 只读路径，其余为数据。文件仅写到 /work/out，须声明文件名。"
               "无网络。简单算术用轻量解释器，最后一行表达式返回值。")


def validate_names(names):
    if (type(names) is not list or not 1 <= len(names) <= 3
            or not all(isinstance(n, str) and n.isascii() and len(n) <= 64 and n.count(".") == 1
                       and n.split(".")[0].replace("_", "").replace("-", "").isalnum()
                       and n.split(".")[1] in (*formats.MIME, "png", "jpg", "jpeg") for n in names)
            or len(set(names)) != len(names)):
        raise Rejected("invalid_arguments", field="outputs")
    return tuple(names)


def needs_workspace(code):
    """Routing hint only. Both runtimes enforce isolation independently."""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return False
    return any(isinstance(n, (ast.ImportFrom, ast.Import))
               or isinstance(n, ast.Name) and n.id in ("open", "print") for n in ast.walk(tree))


def command(cli, image, name, source):
    return [
        *cli, "run", "--rm", "--pull=never", "--name", name, "--interactive",
        "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
        "--user=" + USER, "--cpus=1.0", "--memory=384m", "--memory-swap=512m", "--pids-limit=64",
        "--log-driver=none", "--ulimit", "nofile=128:128", "--ulimit", "fsize=16777216:16777216",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=64m,nr_inodes=2048,mode=1777",
        "--tmpfs", "/work/out:rw,noexec,nosuid,nodev,size=16m,nr_inodes=64,uid=65532,gid=65532,mode=0700",
        "--mount", f"type=bind,source={source},target=/work/in,readonly,bind-propagation=rprivate",
        image,
    ]


@contextmanager
def _slot(root, concurrency):
    """Nonblocking per-UID host pool shared by workers and processes. No queue or daemon."""
    import fcntl

    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Rejected("service_unavailable")
    for index in range(concurrency):
        with open(root / f"slot-{index}", "a", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW, 0o600)) as guard:
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            yield
            return
    raise Rejected("compute_limit")


def _exchange(argv, request, timeout, env):
    # No unbounded communicate(), daemon logs, or user-controlled output bind on the host.
    with tempfile.TemporaryFile() as stdin, selectors.DefaultSelector() as poll:
        stdin.write(encode(request).encode())
        stdin.seek(0)
        until = time.monotonic() + timeout
        with subprocess.Popen(argv, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env) as process:
            try:
                poll.register(process.stdout, selectors.EVENT_READ)
                data = bytearray()
                while time.monotonic() < until:
                    if not poll.select(max(0, until - time.monotonic())):
                        break
                    raw = os.read(process.stdout.fileno(), 65536)
                    if not raw:
                        return process.wait(timeout=max(0, until-time.monotonic())), data
                    data.extend(raw)
                    if len(data) > MAX_REPLY:
                        raise Rejected("compute_limit")
                raise TimeoutError
            finally:
                if process.poll() is None:
                    process.kill()


def _unpack(raw, outputs):
    if len(raw) > MAX_REPLY:
        return Result(code="compute_limit")
    try:
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            raise TypeError
        if set(obj) == {"error", "line"}:
            error, line = obj["error"], obj["line"]
            if error in ("MemoryError", "RecursionError", "TimeoutError"):
                return Result(code="compute_limit")
            return Result(code="compute_error", error=error if error in _GUEST_ERRORS else "RuntimeError",
                          line=line if type(line) is int and 0 < line <= 4096 else 0)
        if (set(obj) != {"value", "files"} or type(obj["files"]) is not list or len(obj["files"]) != len(outputs)
                or len(encode(obj["value"]).encode()) > 32768):
            raise ValueError
        data = tuple(base64.b64decode(blob, validate=True) for blob in obj["files"])
        if any(not 0 < len(b) <= formats.MAX_BYTES for b in data):
            return Result(code="compute_limit")
        return Result(obj["value"], outputs=data)
    except (ValueError, TypeError, OverflowError, RecursionError):
        return Result(code="compute_error")


@dataclass(frozen=True)
class DockerBackend:
    lightweight: object
    cli: tuple
    image: str
    root: Path
    concurrency: int = 1
    description = DESCRIPTION

    @classmethod
    def installed(cls, lightweight, concurrency=1):
        binary = shutil.which("docker")
        socket = Path("/var/run/docker.sock")
        if not binary or not socket.is_socket() or not 1 <= concurrency <= 4:
            raise ValueError("sandbox_unavailable")
        cli = (binary, "--host=unix:///var/run/docker.sock")
        try:
            image = subprocess.check_output([*cli, "image", "inspect", "--format={{.Id}}", IMAGE],
                                            env={"PATH": os.defpath}, stderr=subprocess.DEVNULL, timeout=5).decode().strip()
            if not image.startswith("sha256:") or len(image) != 71 or len(bytes.fromhex(image[7:])) != 32:
                raise ValueError
        except (OSError, ValueError, subprocess.SubprocessError):
            raise ValueError("sandbox_unavailable") from None
        return cls(lightweight, cli, image, Path("/tmp") / f"wechat-v3-workspace-{os.getuid()}", concurrency)

    @property
    def identity(self):
        return f"docker-v1/{self.image}/{self.lightweight.identity}"

    def compute(self, code, inputs, *, anchor, timeout, files=(), outputs=(), drawing=False):
        if not (files or outputs or drawing or needs_workspace(code)):
            return self.lightweight.compute(code, inputs, anchor=anchor, timeout=timeout)
        if outputs:
            validate_names(list(outputs))
        if timeout < 1:
            return Result(code="budget_exhausted")
        name = "v3-work-" + identity()
        try:
            with _slot(self.root, self.concurrency), tempfile.TemporaryDirectory(dir=self.root) as stage:
                source = Path(stage, "in")
                source.mkdir()
                total = 0
                for index, (ext, data) in enumerate(files, 1):
                    total += len(data)
                    if ext not in (*formats.MIME, "png") or not 0 < len(data) <= formats.MAX_BYTES or total > formats.MAX_BATCH:
                        raise Rejected("media_limit")
                    path = source / f"{index}.{ext}"
                    path.write_bytes(data)
                    path.chmod(0o444)
                source.chmod(0o555)
                env = {"PATH": os.defpath, "HOME": stage}
                try:
                    status, raw = _exchange(command(self.cli, self.image, name, source),
                                            {"code": code, "values": inputs, "outputs": outputs}, min(timeout, 25), env)
                    if status:
                        return Result(code="compute_limit" if status in (137, 152, 153) else "service_unavailable")
                    return _unpack(raw, outputs)
                finally:
                    source.chmod(0o700)
                    subprocess.run([*self.cli, "rm", "-f", name], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, timeout=3, check=False)
        except Rejected as exc:
            return Result(code=str(exc))
        except (TimeoutError, subprocess.TimeoutExpired):
            return Result(code="compute_limit")
        except (OSError, subprocess.SubprocessError):
            return Result(code="service_unavailable")
