"""Single-threaded adapter port. Native WeChat access stays in the platform callback."""
from __future__ import annotations

import json
import sqlite3
from base64 import b64decode
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from ..contracts import (
    MAX_SHARE_IMAGES,
    Message,
    Rejected,
    Scope,
    digest,
    encode,
    identifier,
    identity,
    native_media,
    parse,
)
from ..documents import formats as file_formats
from ..media import audio
from ..media import library as media
from ..workspace.assets import MAX_IMAGE
from . import addressing, transfer


@dataclass(frozen=True)
class Payload:
    scope: Scope
    item: str
    text: str
    png: bytes
    wav: bytes = b""
    video: Path | None = None
    originals: tuple[bytes, ...] = ()
    video_sha256: str = ""
    videos: tuple[Path, ...] = ()
    video_sha256s: tuple[str, ...] = ()
    document: Path | None = None
    document_sha256: str = ""
    address: dict | None = None
    order: tuple[str, ...] = ()
    native_output: bool = False
    staging_guard: Callable[[], bool] | None = None

    def ordered(self):
        images = iter(self.originals)
        clips = iter(self.videos or ((self.video,) if self.video else ()))
        # Older image-only journals and callbacks have no explicit part order.
        for kind in self.order or ("image",) * len(self.originals):
            yield kind, self.text if kind == "text" else next(clips) if kind == "video" else next(images)

    def checksums(self):
        vshas = iter(self.video_sha256s or ((self.video_sha256,) if self.video_sha256 else ()))
        return tuple(next(vshas) if kind == "video" else
                     sha256(data.encode() if kind == "text" else data).hexdigest() for kind, data in self.ordered())


@dataclass(frozen=True)
class Confirmation:
    source: str
    digests: tuple[str, ...] = ()
    address: dict | None = None
    native: dict | None = None

    def __post_init__(self):
        identifier(self.source)


@dataclass(frozen=True)
class BeforeSend:
    """Staging failed before anything was submitted to the bound target group."""

    reason: str = ""


def _image_bytes(part, *, original=False):
    raw = b64decode(part["image"], validate=True)
    if part["kind"] != "image" or not 0 < len(raw) <= MAX_IMAGE or sha256(raw).hexdigest() != part["sha256"]:
        raise Rejected("invalid_packet")
    try:
        from ..media.library import inspect_bytes
        mime, _ = inspect_bytes(raw)
    except ImportError:
        raise Rejected("invalid_packet") from None
    if mime != "image/png" and not (original and mime == "image/jpeg"):
        raise Rejected("invalid_packet")
    return raw


def _payload(scope, packet):
    item = identifier(packet["item"])
    if "address" in packet and (packet.get("kind") != "text" or "originals" in packet
            or not isinstance(packet.get("text"), str) or not 0 < len(packet["text"]) <= 2000
            or "\0" in packet["text"]):
        raise Rejected("invalid_packet")
    if "originals" in packet:
        parts=packet["originals"]
        if (not isinstance(parts,list) or not 1 <= len(parts) <= MAX_SHARE_IMAGES + 2 or
                not all(isinstance(p, dict) for p in parts) or
                packet["kind"]!=("image" if len(parts)==1 else "forward_bundle")):
            raise Rejected("invalid_packet")
        order = tuple(part["kind"] for part in parts)
        native_media(order)
        text = packet["text"] if "text" in order else ""
        if "text" in order and (not isinstance(text, str) or not 0 < len(text) <= 2000 or "\0" in text
                                or not text.strip() or sha256(text.encode()).hexdigest() != parts[0]["sha256"]):
            raise Rejected("invalid_packet")
        images = []
        remaining = media.MAX_BATCH
        for part in parts:
            if part["kind"] != "image":
                continue
            image = _image_bytes(part, original=True)
            remaining -= len(image)
            if remaining < 0:
                raise Rejected("invalid_packet")
            images.append(image)
        return Payload(scope, item, text, b"", originals=tuple(images), order=order)
    if packet["kind"] == "text" and isinstance(packet["text"], str) and packet["text"]:
        route = addressing.checked(scope, packet["address"]) if "address" in packet else None
        return Payload(scope, item, packet["text"], b"", address=route)
    if packet["kind"] == "image":
        return Payload(scope, item, "", _image_bytes(packet))
    if packet["kind"] == "voice":
        wav = b64decode(packet["wav"], validate=True)
        if sha256(wav).hexdigest() == packet["sha256"] and audio.normalize(wav) == wav:
            return Payload(scope, item, "", b"", wav)
    raise Rejected("invalid_packet")


def receipt_body(db, binding, attempt, result):
    """Replay the journaled proof even after the group has been disabled."""
    body = {"attempt": attempt, "result": result}
    # A closed room may still have a journal from before original receipts.
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='original_receipts'").fetchone():
        proof = db.execute(
            "SELECT digests FROM original_receipts WHERE b=? AND attempt=?", (binding, attempt)
        ).fetchone()
        if proof:
            body["digests"] = json.loads(proof[0])
    if result == "confirmed" and db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_links'"
    ).fetchone():
        link = db.execute(
            "SELECT l.item FROM reply_links l JOIN submissions s ON s.b=l.b AND s.item=l.item "
            "WHERE s.b=? AND s.attempt=? AND s.result='confirmed' AND l.source!=''", (binding, attempt),
        ).fetchone()
        if link:
            body["reply_item"] = link[0]
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='address_receipts'").fetchone():
                row = db.execute("SELECT proof FROM address_receipts WHERE b=? AND attempt=?", (binding, attempt)).fetchone()
                if row:
                    body["address"] = parse(row[0])
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_receipts'").fetchone():
                row = db.execute("SELECT proof FROM native_receipts WHERE b=? AND attempt=?", (binding, attempt)).fetchone()
                if row:
                    body["native"] = parse(row[0])
    return body


def acknowledge(db, binding, attempt, result, state):
    allowed = ("cancelled", "uncertain") if result == "before_submit" else ("confirmed", "uncertain")
    if state not in allowed or (result == "confirmed" and state != result):
        raise Rejected("conflicting_ack")
    db.execute("UPDATE submissions SET acknowledged=1 WHERE b=? AND attempt=? AND result=?",
               (binding, attempt, result))
    return state


class Device(AbstractContextManager):
    """Use a dedicated journal and authenticated local HTTP client for this adapter."""

    def __init__(self, root: Path, http, scope: Scope, device: str):
        self.scope = scope
        self.device = identifier(device)
        self.binding = digest(scope.key, self.device)
        self.http = http
        self.instance = identity()
        self.generation = ""
        self.lease = ""
        self.yield_preview = False
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = root / "v3-device.sqlite3"
        if self.path.is_symlink():
            raise Rejected("unsafe_path")
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS uploads(
                b TEXT, source TEXT, payload TEXT NOT NULL, blocked TEXT NOT NULL DEFAULT '',
                history INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(b,source)
            );
            CREATE TABLE IF NOT EXISTS media_uploads(
                b TEXT, source TEXT, part TEXT, attempts INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(b,source,part)
            );
            CREATE TABLE IF NOT EXISTS file_uploads(
                b TEXT, source TEXT, part TEXT, attempts INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(b,source,part)
            );
            CREATE TABLE IF NOT EXISTS photo_origins(
                b TEXT, fingerprint TEXT, at INTEGER NOT NULL, PRIMARY KEY(b,fingerprint)
            );
            CREATE TABLE IF NOT EXISTS address_receipts(
                b TEXT, attempt TEXT, proof TEXT NOT NULL, PRIMARY KEY(b,attempt)
            );
            CREATE TABLE IF NOT EXISTS original_receipts(
                b TEXT, attempt TEXT, digests TEXT NOT NULL, PRIMARY KEY(b,attempt)
            );
            CREATE TABLE IF NOT EXISTS native_receipts(
                b TEXT, attempt TEXT, proof TEXT NOT NULL, PRIMARY KEY(b,attempt)
            );
            CREATE TABLE IF NOT EXISTS voice_exports(
                b TEXT, fingerprint TEXT, attempts INTEGER NOT NULL, PRIMARY KEY(b,fingerprint)
            );
            CREATE TABLE IF NOT EXISTS reply_links(
                b TEXT, source TEXT, item TEXT NOT NULL, PRIMARY KEY(b,source), UNIQUE(b,item)
            );
            CREATE TABLE IF NOT EXISTS submissions(
                b TEXT, item TEXT, attempt TEXT NOT NULL, result TEXT NOT NULL,
                acknowledged INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(b,item), UNIQUE(b,attempt)
            );
        """)
        if not any(col[1] == "history" for col in self.db.execute("PRAGMA table_info(uploads)")):
            self.db.execute("ALTER TABLE uploads ADD COLUMN history INTEGER NOT NULL DEFAULT 0")

    def close(self):
        self.db.close()

    def __exit__(self, *exc):
        self.close()

    def headers(self):
        headers = {"X-V3-Binding": self.binding}
        if self.generation:
            headers["X-V3-Generation"] = self.generation
        if self.lease:
            headers["X-V3-Lease"] = self.lease
        return headers

    def post(self, path, data):
        response = self.http.post(path, json=data, headers=self.headers())
        response.raise_for_status()
        return response.json()

    def counters(self):
        pending, blocked = self.db.execute(
            "SELECT count(*) FILTER (WHERE blocked=''),count(*) FILTER (WHERE blocked!='') "
            "FROM uploads WHERE b=?", (self.binding,),
        ).fetchone()
        receipts = self.db.execute(
            "SELECT count(*) FROM submissions WHERE b=? AND acknowledged=0", (self.binding,)
        ).fetchone()[0]
        return {"pending": pending, "blocked": blocked, "receipts": receipts}

    def heartbeat(self, *, read, desktop, rejected, detail=""):
        result = self.post("heartbeat", {"protocol": 3, "instance": self.instance, "read": read,
                                         "desktop": desktop, "rejected": rejected, **self.counters(),
                                         **({"detail": detail} if detail else {})})
        self.lease = identifier(result["lease"])
        self.yield_preview = result.get("yield_preview") is True
        if read == "ok" and result.get("media_refs"):
            transfer.deferred(self, result["media_refs"])
        return result["valid_ms"]

    def stage(self, message: Message, *, history=False):
        """Call before advancing the native input cursor. Retain raw data only until acceptance."""
        body = encode(message.payload())
        old = self.db.execute("SELECT payload FROM uploads WHERE b=? AND source=?",
                              (self.binding, message.key)).fetchone()
        if old:
            if old[0] != body:
                raise Rejected("source_conflict")
            return
        self.db.execute("INSERT INTO uploads(b,source,payload,history) VALUES(?,?,?,?)",
                        (self.binding, message.key, body, int(history)))

    def blocked(self):
        return dict(self.db.execute(
            "SELECT blocked,count(*) FROM uploads WHERE b=? AND blocked!='' GROUP BY blocked", (self.binding,),
        ).fetchall())

    def upload(self, limit=32):
        if type(limit) is not int or not 1 <= limit <= 128:
            raise ValueError("invalid_batch_size")
        rows = self.db.execute("SELECT source,payload,history FROM uploads WHERE b=? AND blocked='' ORDER BY rowid LIMIT ?",
                               (self.binding, limit)).fetchall()
        accepted = 0
        for key, payload, history in rows:
            try:
                message = json.loads(payload)
                if history:
                    if self.post("history", {"events": [message]}).get("accepted") != 1:
                        raise Rejected("missing_ack")
                    response = {"run": None}
                else:
                    response = self.post("events", message)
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
            transfer.accepted(self, message, response)
            accepted += 1
        return accepted

    def media_pending(self):
        return self.db.execute("SELECT count(*) FROM media_uploads WHERE b=?", (self.binding,)).fetchone()[0]

    def upload_media(self, export):
        transfer.step(self, export)

    def files_pending(self):
        return self.db.execute("SELECT count(*) FROM file_uploads WHERE b=?", (self.binding,)).fetchone()[0]

    def upload_files(self, export):
        transfer.step(self, export, documents=True)

    def upload_voice(self, export):
        return transfer.voice_step(self, export)

    def _ack(self, attempt, result):
        body = receipt_body(self.db, self.binding, attempt, result)
        state = self.post("outbox/receipt", body)["state"]
        return acknowledge(self.db, self.binding, attempt, result, state)

    def resolve(self, source):
        """Never treat unconfirmed or cross-conversation quotes as a reply to this bot."""
        row = self.db.execute(
            "SELECT l.item FROM reply_links l JOIN submissions s ON s.b=l.b AND s.item=l.item "
            "WHERE l.b=? AND l.source=? AND s.result='confirmed' AND s.acknowledged=1",
            (self.binding, source),
        ).fetchone()
        return row[0] if row else ""

    def withdraw(self, source):
        """Only call for a trusted withdrawal of this device's own confirmed message."""
        item = self.resolve(source)
        return bool(item and self.post("outbox/withdraw", {"item": item})["withdrawn"])

    def _record(self, payload, attempt, result):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if payload.address:
                try:
                    addressing.validate(payload.address, getattr(result, "address", None))
                except Rejected:
                    result = None
            confirmed = result is True and not payload.order and not payload.originals
            expected = payload.checksums()
            native = getattr(result, "native", None)
            valid = isinstance(result, Confirmation)
            if valid and payload.native_output:
                valid = not result.digests and native == native_media(payload.order)
            elif valid:
                valid = native is None and result.digests == expected and all(k == "image" for k in payload.order)
            if valid:
                confirmed = self.db.execute(
                    "INSERT OR IGNORE INTO reply_links(b,source,item) VALUES(?,?,?)",
                    (self.binding, result.source, payload.item),
                ).rowcount == 1
            if confirmed and payload.address:
                self.db.execute("INSERT INTO address_receipts VALUES(?,?,?)", (self.binding, attempt, encode(result.address)))
            if confirmed and native:
                self.db.execute("INSERT INTO native_receipts VALUES(?,?,?)", (self.binding, attempt, encode(native)))
            elif confirmed and expected:
                self.db.execute("INSERT INTO original_receipts VALUES(?,?,?)",(self.binding,attempt,encode(expected)))
            if isinstance(result, BeforeSend) and payload.native_output and len(payload.order) > 1:
                self.db.execute("UPDATE submissions SET result='before_submit',acknowledged=0 WHERE b=? AND attempt=?",
                                (self.binding, attempt))
                self.db.commit()
                return "before_submit"
            outcome = "confirmed" if confirmed else "uncertain"
            self.db.execute("UPDATE submissions SET result=?,acknowledged=0 WHERE b=? AND attempt=?",
                            (outcome, self.binding, attempt))
            self.db.commit()
            return outcome
        except BaseException:
            self.db.rollback()
            raise

    def reconcile(self):
        # A process may have died during the native call. Reconcile metadata only.
        pending = self.db.execute(
            "SELECT attempt,result FROM submissions WHERE b=? AND acknowledged=0 ORDER BY rowid LIMIT 32",
            (self.binding,),
        ).fetchall()
        for attempt, result in pending:
            self._ack(attempt, result)

    def poll(self, ready, submit, *, formats=()):
        """Submit once. A confirmed native source can also identify a later quoted reply."""
        self.reconcile()
        request = {"ready": ready() is True}
        if formats:
            request["formats"] = list(formats)
            if {"original_image", "forward_bundle"}.intersection(formats):
                request["original_proof"] = True
        packet = self.post("outbox/claim", request)["packet"]
        if not packet:
            return None
        attempt = identifier(packet["attempt"])
        with ExitStack() as pending:
            try:
                if "address" in packet and ("addressing" not in formats or packet["kind"] != "text"):
                    raise Rejected("invalid_packet")
                if packet["kind"] == "file":
                    ext = packet["format"]
                    if "file" not in formats or ext not in file_formats.MIME:
                        raise Rejected("invalid_packet")
                    raw = b64decode(packet["file"], validate=True)
                    if not 0 < len(raw) <= file_formats.MAX_BYTES or sha256(raw).hexdigest() != packet["sha256"]:
                        raise Rejected("invalid_packet")
                    directory = pending.enter_context(TemporaryDirectory(prefix="v3-submit-", dir=self.path.parent))
                    path = Path(directory) / ("output." + ext)
                    path.write_bytes(raw)
                    payload = Payload(self.scope, identifier(packet["item"]), "", b"", document=path,
                                      document_sha256=packet["sha256"])
                elif packet["kind"] == "video":
                    if "video" not in formats:
                        raise Rejected("unsupported_video")
                    directory = pending.enter_context(TemporaryDirectory(prefix="v3-submit-", dir=self.path.parent))
                    path = transfer.receive_video(self, packet, Path(directory))
                    payload = Payload(self.scope, identifier(packet["item"]), "", b"", video=path,
                                      video_sha256=packet["sha256"])
                else:
                    payload = _payload(self.scope, packet)
                    if payload.order and ("original_image" if len(payload.order)==1 else "forward_bundle") not in formats:
                        raise Rejected("unsupported_originals")
                    if any(k != "image" for k in payload.order) and "native_media" not in formats:
                        raise Rejected("unsupported_originals")
                    if "video" in payload.order:
                        if "video" not in formats:
                            raise Rejected("unsupported_video")
                        folder = pending.enter_context(TemporaryDirectory(prefix="v3-submit-", dir=self.path.parent))
                        paths, shas = [], []
                        for idx, kind in enumerate(payload.order):
                            if kind != "video":
                                continue
                            part = packet["originals"][idx]
                            paths.append(transfer.receive_video(
                                self, {**part, "attempt": attempt}, Path(folder),
                                filename=f"clip-{idx}.mp4", with_sha=True,
                            ))
                            shas.append(part["sha256"])
                        payload = replace(payload, video=paths[0], video_sha256=shas[0],
                                          videos=tuple(paths), video_sha256s=tuple(shas))
                    if payload.order and "native_media" in formats:
                        def active():
                            return self.post("outbox/staging", {"attempt": attempt})["active"] is True

                        payload = replace(payload, native_output=True, staging_guard=active)
                    if payload.wav and "voice" not in formats:
                        raise Rejected("unsupported_voice")
            except (ValueError, TypeError, KeyError):
                return self.post("outbox/receipt", {"attempt": attempt, "result": "failed"})["state"]
            except (httpx.HTTPError, OSError):
                return self.post("outbox/receipt", {"attempt": attempt, "result": "before_submit"})["state"]
            return self._submit(payload, attempt, ready, submit)

    def _submit(self, payload, attempt, ready, submit):
        if ready() is not True:
            return self.post("outbox/receipt", {"attempt": attempt, "result": "before_submit"})["state"]
        request = {"attempt": attempt}
        if payload.order:
            request["originals"] = {
                "item": payload.item,
                "kind": "image" if len(payload.order) == 1 else "forward_bundle",
                "digests": list(payload.checksums()),
            }
            if payload.native_output:
                request["originals"]["native"] = native_media(payload.order)
        if self.post("outbox/begin", request)["permit"] is not True:
            return None
        # Record possible submission durably before invoking the non-transactional desktop.
        if not self.db.execute(
            "INSERT OR IGNORE INTO submissions(b,item,attempt,result) VALUES(?,?,?,'uncertain')",
            (self.binding, payload.item, attempt),
        ).rowcount:
            return self.post("outbox/receipt", {"attempt": attempt, "result": "uncertain"})["state"]
        try:
            result = submit(payload) if ready() is True else None
        except Exception:  # noqa: BLE001 - After begin, a driver exception means unknown delivery.
            result = None
        return self._ack(attempt, self._record(payload, attempt, result))
