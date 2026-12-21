"""The parent owns the provider. Each child gets its own clean temporary environment."""

import base64
import hashlib
import json
import subprocess
import sys
import threading
from dataclasses import asdict

from . import KINDS
from .fixed import DATA, Case, encode
from .replay import ROOT, workspace

BOOT = """
import sys
from pathlib import Path
from contextlib import redirect_stdout
source,fixtures,variant,kind,n=sys.argv[1:]
sys.path[:0]=[source,fixtures]
with redirect_stdout(sys.stderr):
    from evals.v3.parity.observation_worker import main
    main(variant,Path(source),Path.cwd(),kind,int(n))
"""
LIMIT = 6
TIMEOUT = 30
INPUT_CHARS = 100_000


def _relay(process, provider):
    stats = {"calls": 0, "inputs": 0, "outputs": 0, "tokens_in": 0, "tokens_out": 0}
    while True:
        line = process.stdout.readline(16_000_000)
        if not line or not line.endswith("\n"):
            raise RuntimeError("missing_worker_response")
        msg = json.loads(line)
        if set(msg) == {"result"}:
            if process.wait(timeout=10) or not stats["calls"]:
                raise RuntimeError("bad_worker_result")
            return dict(msg["result"], **stats)
        if set(msg) != {"model"} or set(msg["model"]) != {"instructions", "messages", "tools"}:
            raise RuntimeError("unexpected_request")
        stats["calls"] += 1
        stats["inputs"] += len(DATA.sub("[image]", line))
        if stats["calls"] > LIMIT or stats["inputs"] > INPUT_CHARS:
            raise RuntimeError("comparison_budget")
        try:
            answer = provider.chat(**msg["model"], timeout_s=TIMEOUT)
        except Exception:  # noqa: BLE001 - Keep provider details out of the worker stream.
            raise RuntimeError("provider_failed") from None
        data = asdict(answer)
        if data.get("usage_reported") and stats["tokens_in"] is not None:
            stats["tokens_in"] += answer.input_tokens
            stats["tokens_out"] += answer.output_tokens
        else:
            stats["tokens_in"] = stats["tokens_out"] = None
        stats["outputs"] += len(answer.content) + sum(len(encode(t)) for t in data["tool_calls"])
        process.stdin.write(encode(data) + "\n")
        process.stdin.flush()


def observe(variant, case, provider, folder):
    if type(case) is not Case or case.kind not in KINDS or type(case.number) is not int or not 0 <= case.number < 200:
        raise ValueError("invalid_sample")
    with workspace(variant) as (wd, source, env):
        cmd = [sys.executable, "-B", "-c", BOOT, str(source), str(ROOT), variant, case.kind, str(case.number)]
        with subprocess.Popen(
            cmd,
            cwd=wd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf8",
        ) as proc:
            watchdog = threading.Timer(LIMIT * TIMEOUT + 60, proc.kill)
            watchdog.start()
            try:
                row = _relay(proc, provider)
            finally:
                watchdog.cancel()
                if proc.poll() is None:
                    proc.kill()
    if row["case_id"] != case.id:
        raise RuntimeError("unpaired_result")
    for digest, payload in row.pop("images").items():
        data = base64.b64decode(payload, validate=True)
        if digest != hashlib.sha256(data).hexdigest() or not data.startswith(b"\x89PNG"):
            raise RuntimeError("invalid_report")
        path = folder / (digest + ".png")
        if not path.exists():
            with path.open("xb") as handle:
                handle.write(data)
        elif hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise RuntimeError("changed_report")
    return row
