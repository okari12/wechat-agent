"""Export only the pinned baseline's code. Never check out a branch or read service data."""

import json
import os
import subprocess
import sys
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from . import BASELINE

ROOT = Path(__file__).resolve().parents[3]
BOOT = """
import sys
from pathlib import Path
source,fixtures,variant,n=sys.argv[1:]
sys.path[:0]=[source,fixtures]
from evals.v3.parity.worker import main
main(variant,int(n),Path(source),Path.cwd())
"""


def export(folder):
    raw = subprocess.check_output(
        ["git", "archive", "--format=zip", BASELINE, "--", "wechat_agent", "skills"], cwd=ROOT, timeout=15
    )
    with ZipFile(BytesIO(raw)) as code:
        for member in code.namelist():
            relative = Path(member)
            if relative.is_absolute() or ".." in relative.parts or relative.parts[0] not in {"wechat_agent", "skills"}:
                raise ValueError("invalid_archive")
            if relative.suffix in (".py", ".md"):
                code.extract(member, folder)


@contextmanager
def workspace(variant):
    if variant not in ("baseline", "candidate"):
        raise ValueError("invalid_comparison")
    with TemporaryDirectory(prefix="wechat-parity-") as path:
        folder = Path(path).resolve()
        source = ROOT
        if variant == "baseline":
            source = folder / "base"
            export(source)
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper() in ("LANG", "PATH", "SYSTEMROOT", "WINDIR", "PYTHONPATH", "PATHEXT", "COMSPEC", "VIRTUAL_ENV")
        }
        env.update(
            {k: str(folder) for k in ("TMP", "TEMP", "TMPDIR", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA")}
        )
        env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1", PYTHONHASHSEED="12", PYTHONUTF8="1")
        yield folder, source, env


def execute(variant, count):
    if type(count) is not int or not 1 <= count <= 200:
        raise ValueError("invalid_comparison")
    with workspace(variant) as (folder, source, env):
        result = subprocess.run(
            [sys.executable, "-B", "-c", BOOT, str(source), str(ROOT), variant, str(count)],
            cwd=folder,
            env=env,
            text=True,
            capture_output=True,
            timeout=420,
            check=False,
            encoding="utf8",
        )
        if result.returncode:
            raise RuntimeError(result.stderr[-1100:])
        return json.loads(result.stdout)
