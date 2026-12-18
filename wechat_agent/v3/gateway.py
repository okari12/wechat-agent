"""Single-scope development transport. Bind only to IPv4 loopback."""
from __future__ import annotations

from base64 import b64encode
from dataclasses import asdict
from hashlib import sha256
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import sqlite3
import time

from . import devices
from .agent import parse
from .assets import load_image
from .contracts import Message, Rejected, digest, encode, identifier
from .reports import as_text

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


class LocalGateway(HTTPServer):
    def __init__(self, app, scope, device, token: str, *, port: int):
        if not token.isascii() or not token.isprintable() or not 32 <= len(token.strip()) <= 256:
            raise ValueError("invalid_adapter_token")
        self.auth = ("Bearer " + token).encode("ascii")
        self.app = app
        self.scope = scope
        self.device = identifier(device)
        self.binding = digest(scope.key, self.device)
        super().__init__(("127.0.0.1", port), _Handler)

    def _claim(self, ready, lease):
        if type(ready) is not bool:
            raise Rejected("invalid_ready")
        delivery = self.app.delivery
        packet = delivery.claim(self.scope, self.device, ready=ready, lease=lease)
        media = {}
        if packet and packet.kind == "image":
            try:
                data = load_image(self.app.store.root, packet.asset)
                media = {"image": b64encode(data).decode("ascii"), "sha256": sha256(data).hexdigest()}
            except (OSError, ValueError):
                packet = delivery.downgrade(self.scope, self.device, packet.attempt, _fallback)
        if not packet:
            return {"packet": None}
        result = asdict(packet)
        del result["asset"]
        return {"packet": {**result, **media}}

    def dispatch(self, path, data, lease):
        app, scope, device = self.app, self.scope, self.device
        if path == "/v3/heartbeat":
            return devices.heartbeat(app, scope, device, data)
        if path != "/v3/outbox/receipt":
            with app.store.read() as db:
                devices.require(db, scope.key, device, lease, app.clock())
        if path == "/v3/events":
            return {"run": app.receive(scope, _message(data))}
        if path == "/v3/history":
            rows = data.get("events")
            if set(data) != {"events"} or not isinstance(rows, list) or not 1 <= len(rows) <= 128:
                raise Rejected("invalid_history")
            app.backfill(scope, [_message(row) for row in rows])
            return {"accepted": len(rows)}
        if path == "/v3/outbox/claim":
            if set(data) != {"ready"}:
                raise Rejected("invalid_claim")
            return self._claim(data["ready"], lease)
        if path == "/v3/outbox/begin":
            if set(data) != {"attempt"}:
                raise Rejected("invalid_attempt")
            return {"permit": app.delivery.begin(scope, device, identifier(data["attempt"]), lease=lease)}
        if path == "/v3/outbox/receipt":
            if set(data) != {"attempt", "result"}:
                raise Rejected("invalid_receipt")
            return {"state": app.delivery.receipt(scope, device, identifier(data["attempt"]), data["result"])}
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

    def handle_error(self, request, client_address):
        # Suppress default tracebacks containing client-controlled data.
        return


class _Handler(BaseHTTPRequestHandler):
    server_version = "WechatAgentLocal"
    sys_version = ""
    timeout = 3

    def log_message(self, *args):
        return

    def respond(self, status, obj):
        raw = encode(obj).encode("utf8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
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
        remaining = min(4 * MAX_BODY, int(value))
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
        if binding != [self.server.binding]:
            return self.reject_unread(409, "wrong_binding")
        if self.headers.get_content_type() != "application/json":
            return self.reject_unread(415, "json_required")
        lengths = self.headers.get_all("Content-Length", [])
        if (self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1
                or not lengths[0].isascii() or not lengths[0].isdecimal() or len(lengths[0]) > 9):
            return self.respond(400, {"error": "invalid_length"})
        length = int(lengths[0])
        if length > MAX_BODY:
            return self.reject_unread(413, "too_large")
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise Rejected("incomplete")
            data = parse(body.decode("utf-8"), max_chars=MAX_BODY)
            leases = self.headers.get_all("X-V3-Lease", [])
            result = self.server.dispatch(self.path, data, leases[0] if len(leases) == 1 else "")
        except Rejected as exc:
            status = {"device_busy": 409, "stale_device": 409, "intake_paused": 409,
                      "source_conflict": 409, "scope_disabled": 403, "run_not_found": 404,
                      "attempt_not_found": 404, "not_found": 404}.get(str(exc), 400)
            return self.respond(status, {"error": str(exc)})
        except (ValueError, TimeoutError):
            return self.respond(400, {"error": "invalid_request"})
        except (sqlite3.Error, OSError):
            return self.respond(503, {"error": "storage_unavailable"})
        except Exception:
            return self.respond(500, {"error": "internal_error"})
        self.respond(200, result)
