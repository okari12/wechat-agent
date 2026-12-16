"""A bounded nonblocking queue and a single SQLite writer independent of chat storage."""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import re
import sqlite3
import threading
import time
from dataclasses import astuple

from .events import Event

SCHEMA = """
CREATE TABLE IF NOT EXISTS events(
    trace TEXT NOT NULL, span TEXT NOT NULL, parent TEXT NOT NULL,
    stage TEXT NOT NULL, status TEXT NOT NULL, name TEXT NOT NULL,
    reason TEXT NOT NULL, started REAL NOT NULL, duration REAL NOT NULL,
    count INTEGER NOT NULL, command TEXT NOT NULL, attempt TEXT NOT NULL,
    adapter TEXT NOT NULL, version TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS timeline ON events(trace,started);
CREATE INDEX IF NOT EXISTS retention ON events(started);
"""
DAY = 86400
MAX_PAGES = 32768  # 128 MiB with 4 KiB pages; WAL checkpointed independently.


def _prune(conn, now):
    conn.execute("DELETE FROM events WHERE started<?", (now - 30 * DAY,))
    # Keep all operational counters for comparisons. For fast, successful replies
    # thin only secondary timings after an hour. A stable sample follows each trace.
    conn.execute("""
        DELETE FROM events WHERE started<? AND stage IN
        ('wait','prompt','assembly','render','defer','context','policy','queue','voice_ready')
        AND (started<? OR (status='ok' AND duration<2000 AND substr(trace,1,1) NOT IN ('0','1')
          AND EXISTS(SELECT 1 FROM events e WHERE e.trace=events.trace AND e.status='sent')
          AND NOT EXISTS(SELECT 1 FROM events e WHERE e.trace=events.trace
            AND (e.status IN ('failed','uncertain','rejected','retry') OR e.duration>=5000))))
    """, (now - 3600, now - 7 * DAY))
    pages = conn.execute("PRAGMA page_count").fetchone()[0]
    free = conn.execute("PRAGMA freelist_count").fetchone()[0]
    if pages - free > MAX_PAGES * 0.88:
        conn.execute("DELETE FROM events WHERE started <= (SELECT started FROM events "
                     "ORDER BY started LIMIT 1 OFFSET (SELECT count(*)/5 FROM events))")


def _policy(config):
    """Compare process defaults without writing names, settings or credentials."""
    from .events import token

    fields = (
        "heartflow_mode", "in_dialog_window_s", "proactive_cooldown_s", "ambient_probe_every_n",
        "max_model_turns", "max_tool_calls", "turn_timeout_s", "group_cooldown_s", "group_hourly_cap",
        "video_max_duration_s", "video_send_max_mb", "bilibili_video_max_duration_s", "optional_skills",
    )
    signature = tuple((name, getattr(config, name, None)) for name in fields)
    return int(token(repr(signature))[:7], 16) or 1


def running_version(root, data_dir):
    """A browser-only deployment can advance the active link without changing the running code."""
    try:
        if (root / "data").samefile(data_dir):
            sha = json.loads((root / ".release.json").read_text("utf-8"))["sha"]
            if isinstance(sha, str) and re.fullmatch("[0-9a-f]{40}", sha):
                return sha[:12]
    except (OSError, KeyError, TypeError, ValueError):
        pass
    return ""


class Recorder:
    def __init__(self, config, capacity=2048):
        self.path = config.data_dir / "traces.sqlite3"
        self._release = config.data_dir / "deploy_state" / "deployed_sha"
        self._running = running_version(Path(__file__).resolve().parents[2], config.data_dir)
        self._queue = queue.Queue(maxsize=max(1, capacity))
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="message-metrics")
        self._adapter = ""
        self.policy = _policy(config)
        self._cleanup = 0
        self._conn = None
        self.dropped = self.written = self.excluded = self.errors = 0
        self._thread.start()

    @property
    def adapter(self):
        return self._adapter

    @adapter.setter
    def adapter(self, value):
        self._adapter = value if type(value) is str and re.fullmatch("[a-f0-9]{16}", value) else ""

    def stats(self):
        return dict(dropped=self.dropped, written=self.written, excluded=self.excluded,
                    errors=self.errors, queued=self._queue.qsize())

    def submit(self, event):
        if not self._stop.is_set():
            try:
                self._queue.put_nowait(event)
                return
            except queue.Full:
                pass
        self.dropped += 1

    def flush(self, timeout=2.0):
        if self._stop.is_set():
            return not self._thread.is_alive()
        barrier = threading.Event()
        deadline = time.monotonic() + timeout
        try:
            self._queue.put(barrier, timeout=timeout)
        except queue.Full:
            return False
        return barrier.wait(max(0, deadline - time.monotonic()))

    def close(self, timeout=2.0):
        self._stop.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        self._thread.join(timeout)

    def _version(self):
        if self._running:
            return self._running
        try:
            with self._release.open(encoding="ascii") as f:
                value = f.read(80).strip()
            if re.fullmatch("[0-9a-f]{40}", value):
                return value[:12]
        except (OSError, UnicodeError):
            pass
        return "local"

    def _connect(self):
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
        self._conn = sqlite3.connect(self.path, timeout=0.15)
        self._conn.execute("PRAGMA page_size=4096")
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA journal_size_limit=4194304")
        self._conn.execute(f"PRAGMA max_page_count={MAX_PAGES}")
        self._conn.executescript(SCHEMA)
        self._cleanup = 0

    def _write(self, batch):
        if self._conn is None:
            self._connect()
        version = self._version()
        with self._conn as c:
            now = time.time()
            if now >= self._cleanup:
                _prune(c, now)
                self._cleanup = now + 300
            c.executemany("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (astuple(event) + (version,) for event in batch))
        self.written += len(batch)

    def _disconnect(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None

    def _run(self):
        try:
            while not self._stop.is_set() or not self._queue.empty():
                try:
                    item = self._queue.get(timeout=0.5)
                except queue.Empty:
                    continue
                batch = []
                while isinstance(item, Event):
                    batch.append(item)
                    item = None
                    if len(batch) >= 128:
                        break
                    try:
                        item = self._queue.get_nowait()
                    except queue.Empty:
                        break
                if batch:
                    try:
                        self._write(batch)
                    except Exception:
                        self.errors += 1
                        self.dropped += len(batch)
                        self._disconnect()
                if isinstance(item, threading.Event):
                    item.set()
        finally:
            self._disconnect()
