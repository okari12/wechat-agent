"""One isolated process per build. Set the import root before loading either implementation."""

import gc
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from . import KINDS
from .fixed import NOW, Case, failure


class Connection(sqlite3.Connection):
    begin_ns = 0

    def execute(self, sql, *args, **kwargs):
        if not sql.startswith("BEGIN IMMEDIATE"):
            return super().execute(sql, *args, **kwargs)
        start = time.perf_counter_ns()
        try:
            return super().execute(sql, *args, **kwargs)
        finally:
            Connection.begin_ns += time.perf_counter_ns() - start


def rss():
    if sys.platform not in ("linux", "darwin"):
        return None
    try:
        return int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(os.getpid())], timeout=3))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def run_turn(session, case):
    request = session.prepare(case)
    model = session.model
    Connection.begin_ns = 0
    start = time.perf_counter_ns()
    parts = session.turn(request)
    ms = (time.perf_counter_ns() - start) / 1e6
    begin = Connection.begin_ns / 1e6
    confirmed, checks = session.check(case, parts)
    reason = failure(case, model, parts, confirmed, checks)
    return {
        "case_id": case.id,
        "confirmed": confirmed,
        "ok": not reason,
        "ms": round(ms, 4),
        "begin_ms": round(begin, 5),
        "calls": model.calls,
        "inputs": model.inputs,
        "outputs": model.outputs,
        "images": model.images,
        "failure": reason,
        "parts": [p[0] for p in parts],
    }


def blocked(*args, **kwargs):
    raise OSError("offline")


@contextmanager
def isolated(variant, source, folder):
    real_connect = sqlite3.connect

    def connect(*a, **kw):
        return real_connect(*a, factory=Connection, **kw)

    def resolve(host, *args, **kw):
        if host != "reading.example":
            raise OSError("offline")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    with (
        patch("socket.getaddrinfo", resolve),
        patch.object(socket.socket, "connect", blocked),
        patch("sqlite3.connect", connect),
        patch("time.time", lambda: NOW / 1000),
    ):
        if variant == "baseline":
            from .legacy import Session
        else:
            from .candidate import Session
        import wechat_agent

        if Path(wechat_agent.__file__).resolve().parent != source / "wechat_agent":
            raise RuntimeError("wrong_source")
        with Session(folder, source) as session:
            yield session


def main(variant, count, source, folder):
    with isolated(variant, source, folder) as session:
        groups = {kind: [] for kind in KINDS}
        for index in range(-1, count):
            for offset in range(len(KINDS)):
                kind = KINDS[(offset + index) % len(KINDS)]
                row = run_turn(session, Case(kind, index))
                if index >= 0:
                    groups[kind].append(row)
            if index < 0:
                gc.collect()
                warm = rss()
        gc.collect()
        print(json.dumps({"groups": groups, "warm_kib": warm, "idle_kib": rss()}))
