"""Bound development transport. A peer or an explicitly enrolled account on IPv4 loopback."""
from __future__ import annotations

import json
import sqlite3
import time
from base64 import b64encode
from dataclasses import asdict
from hashlib import sha256
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from threading import BoundedSemaphore

from ..activity.trace_detail import MEDIA_REASONS
from ..contracts import (
    MAX_SHARE_IMAGES,
    Message,
    Rejected,
    digest,
    encode,
    identifier,
    parse,
)
from ..documents import formats as file_formats
from ..media import audio, video
from ..media import library as media
from ..media.library import MAX_BATCH
from ..reporting.reports import as_text
from ..workspace.assets import (
    load_document,
    load_image,
    load_voice,
    read_chunk,
    video_info,
)
from . import devices, directory

MAX_BODY = 256 * 1024


def _message(data):
    if not isinstance(data, dict):
        raise Rejected("invalid_event")
    try:
        return Message(**data)
    except TypeError:
        raise Rejected("invalid_event") from None


def _fallback(data):
    return "长图暂时无法读取，先发文字版。\n" + as_text(json.loads(data))


class LocalGateway(ThreadingMixIn, HTTPServer):
    """Slow attachment readers must not hold up the foreground heartbeat or acknowledgments."""

    def process_request(self, request, client_address):
        self.slots.acquire()
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def __init__(self, app, scope, device, token: str, *, port: int, account=None):
        if not token.isascii() or not token.isprintable() or not 32 <= len(token.strip()) <= 256:
            raise ValueError("invalid_adapter_token")
        self.auth = ("Bearer " + token).encode("ascii")
        self.app = app
        self.slots = BoundedSemaphore(8)
        self.decoders = BoundedSemaphore(2)
        self.scope = scope
        self.device = identifier(device)
        if (scope is None) != (account is not None):
            raise ValueError("ambiguous_binding")
        self.account = identifier(account) if account is not None else None
        self.binding = digest("directory", account, self.device) if self.account else digest(scope.key, self.device)
        if self.account:
            directory.bind(app.store, self.account, self.device)
        super().__init__(("127.0.0.1", port), _Handler)

    def handle_error(self, request, client_address):
        # Suppress default tracebacks containing client-controlled data.
        return


class _Channel:
    """Per-request binding. Threaded requests never change the server's scope."""

    def __init__(self, server, binding, generation, path):
        self.app, self.device, self.decoders = server.app, server.device, server.decoders
        self.account, self.binding, self.generation = server.account, binding, generation
        self.catalog = bool(self.account and path == "/v3/groups")
        if not self.account or self.catalog:
            if binding != server.binding:
                raise Rejected("wrong_binding")
            self.scope = server.scope
        else:
            with self.app.store.read() as db:
                self.scope = self.resolve(db, self.app.clock(), receipt=path == "/v3/outbox/receipt")

    def resolve(self, db, now, **kw):
        return directory.resolve(db, self.account, self.device, self.binding, self.generation, now, **kw)

    def _claim(self, ready, lease, formats, original_proof=False):
        if type(ready) is not bool:
            raise Rejected("invalid_ready")
        delivery = self.app.delivery
        packet = delivery.claim(self.scope, self.device, ready=ready, lease=lease, native_address="addressing" in formats)
        media = {}
        if packet and packet.parts:
            fmt = "original_image" if packet.kind == "image" else "forward_bundle"
            mixed = any(not path or path.endswith(".mp4") for path, _ in packet.parts)
            reason = ("format_unsupported" if fmt not in formats else
                      "format_unsupported" if mixed and "native_media" not in formats else
                      "format_unsupported" if mixed and packet.asset and "video" not in formats else
                      "proof_unsupported" if not original_proof else
                      "device_unverified" if (self.scope.key, self.device, fmt) not in self.app.verified_original_devices
                      else "")
            try:
                if reason:
                    raise ValueError(reason)
                ordered, left = [], MAX_BATCH
                for path, expected in packet.parts:
                    if not path:
                        ordered.append({"kind": "text", "sha256": expected})
                        continue
                    if path.endswith(".mp4"):
                        size, checksum = video_info(self.app.store.root, path)
                        with self.app.store.read() as db:
                            cfg = video.settings(db, self.scope.key)
                        if (packet.kind != "forward_bundle" and path != packet.asset) or checksum != expected or not cfg.enabled or size > cfg.send_mb * video.MiB:
                            raise ValueError("invalid_video")
                        ordered.append({"kind": "video", "sha256": expected, "size": size})
                        continue
                    data = load_image(self.app.store.root, path)
                    left -= len(data)
                    if left < 0 or sha256(data).hexdigest() != expected:
                        raise ValueError("changed_file")
                    ordered.append({"kind":"image","sha256":expected,"image":b64encode(data).decode("ascii")})
                media={"originals":ordered}
            except (ValueError,OSError):
                packet = delivery.downgrade(self.scope, self.device, packet.attempt, _fallback,
                                            reason=reason or "asset_unavailable")
        if packet and packet.kind == "file":
            try:
                if "file" not in formats:
                    raise ValueError("unsupported_file")
                ext, data = load_document(self.app.store.root, packet.asset)
                media = {"format": ext, "file": b64encode(data).decode("ascii"), "sha256": sha256(data).hexdigest()}
            except (OSError, ValueError):
                packet = delivery.downgrade(self.scope, self.device, packet.attempt, _fallback,
                                            reason="asset_unavailable" if "file" in formats else "format_unsupported")
        if packet and packet.kind == "video":
            try:
                if "video" not in formats:
                    raise ValueError("unsupported_video")
                size, checksum = video_info(self.app.store.root, packet.asset)
                media = {"size": size, "sha256": checksum}
            except (OSError, ValueError):
                packet = delivery.downgrade(self.scope, self.device, packet.attempt, _fallback,
                                            reason="asset_unavailable" if "video" in formats else "format_unsupported")
        if packet and not packet.parts and packet.kind in ("image", "voice"):
            try:
                if packet.kind == "voice" and "voice" not in formats:
                    raise ValueError("unsupported_voice")
                field, fetch = ("wav", load_voice) if packet.kind == "voice" else ("image", load_image)
                data = fetch(self.app.store.root, packet.asset)
                media = {field: b64encode(data).decode("ascii"), "sha256": sha256(data).hexdigest()}
            except (OSError, ValueError):
                unsupported = packet.kind == "voice" and "voice" not in formats
                packet = delivery.downgrade(self.scope, self.device, packet.attempt, _fallback,
                                            reason="format_unsupported" if unsupported else "asset_unavailable")
        if not packet:
            return {"packet": None}
        result = asdict(packet)
        del result["asset"]
        del result["parts"]
        if packet.address is None:
            del result["address"]
        return {"packet": {**result, **media}}

    def guard(self, lease):
        def check(db, now):
            if self.account:
                self.resolve(db, now)
            return devices.require(db, self.scope.key, self.device, lease, now)
        return check

    def _input(self, path):
        return {"/v3/voice": self.app.voice, "/v3/media": self.app.media,
                "/v3/files": self.app.files, "/v3/clips": self.app.clips}[path]

    def upload(self, body, lease, ticket, checksum, *, path):
        channel = self._input(path)
        with self.decoders:
            state = channel.upload(self.scope, ticket, body, checksum, guard=self.guard(lease))
        return {"state": state}

    def dispatch(self, path, data, lease):
        app, scope, device = self.app, self.scope, self.device
        if self.catalog:
            return directory.sync(app, self.account, device, data)
        if path == "/v3/heartbeat":
            def check(db, now):
                self.resolve(db, now, instance=data["instance"])
            return devices.heartbeat(app, scope, device, data, guard=check if self.account else None)
        if path != "/v3/outbox/receipt":
            with app.store.read() as db:
                now = app.clock()
                devices.require(db, scope.key, device, lease, now)
                if self.account and path == "/v3/outbox/pending" and not data:
                    self.resolve(db, now)
                    return {"pending": app.delivery.pending(db, scope.key, now)}
        if path == "/v3/events":
            message = _message(data)
            result = {"run": app.receive(scope, message, guard=self.guard(lease))}
            if (getattr(app, "fast_provider", None) and scope.kind == "group"
                    and (message.kind in ("image", "video") or result["run"] and message.kind == "text"
                         and not message.reply_to and not message.link)):
                result["deferred_media"] = True
            if message.files:
                result["files"] = app.files.tickets(scope, message.key)
            elif message.kind == "image" or message.images:
                result["media"] = app.media.tickets(scope, message.key)
            elif result["run"] and message.kind == "text" and message.addressed and not message.text.strip():
                with app.store.read() as db:
                    prior = db.execute("SELECT event FROM media_renewals WHERE s=? AND run=?",
                                       (scope.key, result["run"])).fetchone()
                if prior and app.media.tickets(scope, prior[0]):
                    result["retry_photo"] = prior[0]
            elif result["run"] and message.kind == "text" and (tickets := app.clips.tickets(scope, message.key)):
                result["clips"] = tickets
            return result
        if path == "/v3/voice/pending" and not data:
            return {"voice": app.voice.pending(scope)}
        route, _, action = path.rpartition("/")
        if route in ("/v3/media", "/v3/files", "/v3/voice", "/v3/clips"):
            channel = self._input(route)
            if action == "pending" and route != "/v3/voice" and set(data) == {"source"}:
                return {route[4:]: channel.tickets(scope, data["source"])}
            if action == "unavailable":
                options = {}
                if route in ("/v3/media", "/v3/clips") and "reason" in data:
                    reason = data["reason"]
                    if not isinstance(reason, str) or reason not in MEDIA_REASONS:
                        raise Rejected("invalid_reason")
                    options["reason"] = reason
                if set(data) != {"ticket", *options}:
                    raise Rejected("invalid_ticket")
                return {"state": channel.unavailable(scope, data["ticket"], guard=self.guard(lease), **options)}
        if path == "/v3/history":
            rows = data.get("events")
            if set(data) != {"events"} or not isinstance(rows, list) or not 1 <= len(rows) <= 128:
                raise Rejected("invalid_history")
            app.backfill(scope, [_message(row) for row in rows], guard=self.guard(lease))
            return {"accepted": len(rows)}
        if path == "/v3/outbox/claim":
            formats = data.get("formats", [])
            proof = data.get("original_proof", False)
            if (set(data) - {"formats", "original_proof"} != {"ready"} or not isinstance(formats, list)
                    or type(proof) is not bool
                    or len(formats) > 7 or any(f not in ("voice", "video", "file", "original_image", "forward_bundle", "addressing", "native_media") for f in formats)
                    or len(set(formats)) != len(formats)):
                raise Rejected("invalid_claim")
            return self._claim(data["ready"], lease, formats, proof)
        if path == "/v3/outbox/chunk":
            if set(data) - {"sha256"} != {"attempt", "offset"}:
                raise Rejected("invalid_chunk")
            sha = data.get("sha256", "")
            if sha and (not isinstance(sha, str) or len(sha) != 64):
                raise Rejected("invalid_chunk")
            name = app.delivery.video_asset(scope, device, identifier(data["attempt"]), lease, checksum=sha)
            return read_chunk(app.store.root, name, data["offset"])
        if path == "/v3/outbox/begin":
            if set(data) - {"originals"} != {"attempt"}:
                raise Rejected("invalid_attempt")
            return {"permit": app.delivery.begin(scope, device, identifier(data["attempt"]), lease=lease,
                                                  originals=data.get("originals"),
                                                  verified=app.verified_original_devices)}
        if path == "/v3/outbox/withdraw" and set(data) == {"item"}:
            return {"withdrawn": app.delivery.withdraw(scope, device, identifier(data["item"]), lease=lease)}
        if path == "/v3/outbox/staging" and set(data) == {"attempt"}:
            return {"active": app.delivery.staging(scope, device, identifier(data["attempt"]), lease,
                                                   app.verified_original_devices)}
        if path == "/v3/outbox/receipt":
            digests=data.get("digests",[])
            if (set(data)-{"digests", "reply_item", "address", "native"} != {"attempt", "result"} or not isinstance(digests,list)
                    or len(digests) > MAX_SHARE_IMAGES or any(not isinstance(h,str) or len(h)!=64 for h in digests)):
                raise Rejected("invalid_receipt")
            return {"state": app.delivery.receipt(scope, device, identifier(data["attempt"]), data["result"],
                                                  native=data.get("native"), verified=app.verified_original_devices,
                                                  digests=digests, reply_item=data.get("reply_item"), address=data.get("address"))}
        if path == "/v3/runs/amend":
            if set(data) != {"run", "revision", "event"}:
                raise Rejected("invalid_amendment")
            return {"revision": app.amend(scope, identifier(data["run"]), data["revision"], _message(data["event"]))}
        if path in ("/v3/runs/status", "/v3/runs/cancel"):
            if set(data) != {"actor", "run"}:
                raise Rejected("invalid_run")
            actor, run = identifier(data["actor"]), identifier(data["run"])
            if path == "/v3/runs/status":
                return app.status(scope, actor, run)
            return {"cancelled": app.cancel(scope, actor, run)}
        raise Rejected("not_found")


class _Handler(BaseHTTPRequestHandler):
    server_version = "WechatAgentLocal"
    sys_version = ""
    timeout = 3

    def log_message(self, *args):
        return

    def respond(self, status, obj):
        binary = isinstance(obj, bytes)
        raw = obj if binary else encode(obj).encode("utf8")
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream" if binary else "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def reject_unread(self, status, reason):
        # On Windows closing with unread bytes can reset the connection and lose the
        # error response. Never parse the body or wait on unbounded or ambiguous frames.
        self.respond(status, {"error": reason})
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(lengths) != 1:
            return
        value = lengths[0]
        if not value.isascii() or not value.isdecimal() or len(value) > 9:
            return
        remaining = min(media.MAX_BYTES + 65536, int(value))
        deadline = time.monotonic() + 0.25
        try:
            while remaining and (left := deadline - time.monotonic()) > 0:
                self.connection.settimeout(left)
                chunk = self.rfile.read1(min(64 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass

    def do_POST(self):
        auth = self.headers.get_all("Authorization", [])
        if len(auth) != 1 or not compare_digest(auth[0].encode("latin1"), self.server.auth):
            return self.reject_unread(401, "unauthorized")
        binding = self.headers.get_all("X-V3-Binding", [])
        versions = self.headers.get_all("X-V3-Generation", [])
        if len(binding) != 1 or len(versions) > 1:
            return self.reject_unread(409, "wrong_binding")
        try:
            channel = _Channel(self.server, binding[0], versions[0] if versions else "", self.path)
        except Rejected as exc:
            return self.reject_unread(403 if str(exc) == "scope_disabled" else 409, str(exc))
        except sqlite3.Error:
            return self.reject_unread(503, "storage_unavailable")
        limits = {"/v3/media": media.MAX_BYTES, "/v3/voice": audio.MAX_WAV,
                  "/v3/files": file_formats.MAX_BYTES, "/v3/clips": video.INBOUND_BYTES}
        raw = self.path in limits
        expected = "application/octet-stream" if raw else "application/json"
        if self.headers.get_content_type() != expected or len(self.headers.get_all("Content-Type", [])) != 1:
            return self.reject_unread(415, "binary_required" if raw else "json_required")
        lengths = self.headers.get_all("Content-Length", [])
        if (self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1
                or not lengths[0].isascii() or not lengths[0].isdecimal() or len(lengths[0]) > 9):
            return self.respond(400, {"error": "invalid_length"})
        length = int(lengths[0])
        if length > limits.get(self.path, MAX_BODY):
            return self.reject_unread(413, "too_large")
        leases = self.headers.get_all("X-V3-Lease", [])
        lease = leases[0] if len(leases) == 1 else ""
        if raw:
            tickets = self.headers.get_all("X-V3-Ticket", [])
            checksums = self.headers.get_all("X-V3-SHA256", [])
            if len(tickets) != 1 or len(checksums) != 1:
                return self.reject_unread(400, "invalid_ticket")
            try:
                with self.server.app.store.read() as db:
                    channel.guard(lease)(db, self.server.app.clock())
            except Rejected as exc:
                return self.reject_unread(409, str(exc))
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise Rejected("incomplete")
            if raw:
                result = channel.upload(body, lease, tickets[0], checksums[0], path=self.path)
            else:
                data = parse(body.decode("utf-8"), max_chars=MAX_BODY)
                result = channel.dispatch(self.path, data, lease)
        except Rejected as exc:
            status = {"wrong_binding": 409, "directory_stale": 409, "device_busy": 409, "stale_device": 409, "intake_paused": 409,
                      "media_conflict": 409, "source_conflict": 409, "scope_disabled": 403, "run_not_found": 404,
                      "attempt_not_found": 404, "not_found": 404}.get(str(exc), 400)
            return self.respond(status, {"error": str(exc)})
        except (ValueError, TimeoutError):
            return self.respond(400, {"error": "invalid_request"})
        except (sqlite3.Error, OSError):
            return self.respond(503, {"error": "storage_unavailable"})
        except Exception:  # noqa: BLE001 - Only fixed codes may reach the device.
            return self.respond(500, {"error": "internal_error"})
        self.respond(200, result)
