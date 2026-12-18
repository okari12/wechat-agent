"""Single-threaded adapter port. Native WeChat access stays in the platform callback."""
from __future__ import annotations

from base64 import b64decode
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

import httpx

from .assets import MAX_IMAGE
from .contracts import Message, Rejected, Scope, digest, encode, identifier


@dataclass(frozen=True)
class Payload:
    scope: Scope
    item: str
    text: str
    png: bytes


def _payload(scope, packet):
    item = identifier(packet["item"])
    if packet["kind"] == "text" and isinstance(packet["text"], str) and packet["text"]:
        return Payload(scope, item, packet["text"], b"")
    if packet["kind"] == "image":
        png = b64decode(packet["image"], validate=True)
        if (len(png) <= MAX_IMAGE and png.startswith(b"\x89PNG\r\n\x1a\n")
                and sha256(png).hexdigest() == packet["sha256"]):
            return Payload(scope, item, "", png)
    raise Rejected("invalid_packet")


class Device(AbstractContextManager):
    """Use a dedicated journal and authenticated local HTTP client for this adapter."""

    def __init__(self, root: Path, http, scope: Scope, device: str):
        self.scope = scope
        self.binding = digest(scope.key, identifier(device))
        self.http = http
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = root / "v3-device.sqlite3"
        if self.path.is_symlink():
            raise Rejected("unsafe_path")
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS uploads(
                b TEXT, source TEXT, payload TEXT NOT NULL, blocked TEXT NOT NULL DEFAULT '', PRIMARY KEY(b,source)
            );
            CREATE TABLE IF NOT EXISTS submissions(
                b TEXT, item TEXT, attempt TEXT NOT NULL, result TEXT NOT NULL,
                acknowledged INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(b,item), UNIQUE(b,attempt)
            );
        """)

    def close(self):
        self.db.close()

    def __exit__(self, *exc):
        self.close()

    def post(self, path, data):
        response = self.http.post(path, json=data, headers={"X-V3-Binding": self.binding})
        response.raise_for_status()
        return response.json()

    def stage(self, message: Message):
        """Call before advancing the native input cursor. Retain raw data only until acceptance."""
        body = encode(asdict(message))
        old = self.db.execute("SELECT payload FROM uploads WHERE b=? AND source=?",
                              (self.binding, message.key)).fetchone()
        if old:
            if old[0] != body:
                raise Rejected("source_conflict")
            return
        self.db.execute("INSERT INTO uploads(b,source,payload) VALUES(?,?,?)", (self.binding, message.key, body))

    def blocked(self):
        return dict(self.db.execute(
            "SELECT blocked,count(*) FROM uploads WHERE b=? AND blocked!='' GROUP BY blocked", (self.binding,),
        ).fetchall())

    def upload(self, limit=32):
        if type(limit) is not int or not 1 <= limit <= 128:
            raise ValueError("invalid_batch_size")
        rows = self.db.execute("SELECT source,payload FROM uploads WHERE b=? AND blocked='' ORDER BY rowid LIMIT ?",
                               (self.binding, limit)).fetchall()
        accepted = 0
        for key, payload in rows:
            try:
                response = self.post("events", json.loads(payload))
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in (400, 409, 413):
                    raise
                error = exc.response.json().get("error")
                if error not in ("source_conflict", "too_large", "invalid_event", "invalid_body"):
                    raise
                self.db.execute("UPDATE uploads SET blocked=? WHERE b=? AND source=?",
                                (error, self.binding, key))
                continue
            if "run" not in response:
                raise Rejected("missing_ack")
            self.db.execute("DELETE FROM uploads WHERE b=? AND source=?", (self.binding, key))
            accepted += 1
        return accepted

    def _ack(self, attempt, result):
        state = self.post("outbox/receipt", {"attempt": attempt, "result": result})["state"]
        if state not in ("confirmed", "uncertain") or (result == "confirmed" and state != result):
            raise Rejected("conflicting_ack")
        self.db.execute("UPDATE submissions SET acknowledged=1 WHERE b=? AND attempt=? AND result=?",
                        (self.binding, attempt, result))
        return state

    def reconcile(self):
        # A process may have died during the native call. Reconcile metadata only.
        pending = self.db.execute(
            "SELECT attempt,result FROM submissions WHERE b=? AND acknowledged=0 ORDER BY rowid LIMIT 32",
            (self.binding,),
        ).fetchall()
        for attempt, result in pending:
            self._ack(attempt, result)

    def poll(self, ready, submit):
        """Submit at most one item. Return True from submit only with platform confirmation."""
        self.reconcile()
        packet = self.post("outbox/claim", {"ready": ready() is True})["packet"]
        if not packet:
            return None
        attempt = identifier(packet["attempt"])
        try:
            payload = _payload(self.scope, packet)
        except (ValueError, TypeError, KeyError):
            return self.post("outbox/receipt", {"attempt": attempt, "result": "failed"})["state"]
        if ready() is not True:
            return self.post("outbox/receipt", {"attempt": attempt, "result": "before_submit"})["state"]
        if self.post("outbox/begin", {"attempt": attempt})["permit"] is not True:
            return None
        # Record possible submission durably before invoking the non-transactional desktop.
        if not self.db.execute(
            "INSERT OR IGNORE INTO submissions(b,item,attempt,result) VALUES(?,?,?,'uncertain')",
            (self.binding, payload.item, attempt),
        ).rowcount:
            return self.post("outbox/receipt", {"attempt": attempt, "result": "uncertain"})["state"]
        try:
            confirmed = ready() is True and submit(payload) is True
        except Exception:
            confirmed = False
        outcome = "confirmed" if confirmed else "uncertain"
        self.db.execute("UPDATE submissions SET result=? WHERE b=? AND attempt=?",
                        (outcome, self.binding, attempt))
        return self._ack(attempt, outcome)
