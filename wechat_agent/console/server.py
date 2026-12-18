"""Independent private web listener for one running agent. No gateway routes."""
from __future__ import annotations

import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import ssl
import threading
import time

from wechat_agent.billing import BudgetExceeded

STATIC = Path(__file__).resolve().parents[2] / "scripts/console"
ASSETS = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/style.css": ("style.css", "text/css"), "/online.css": ("online.css", "text/css"),
          "/online.js": ("online.js", "text/javascript")}
MAX_BODY = 1_048_576


def _drain_rejected_upload(handler):
    # Closing with unread data can reset the socket on Windows before the
    # client sees the rejection. Discard in small chunks after the reply.
    sizes = handler.headers.get_all("Content-Length", [])
    if len(sizes) != 1 or not re.fullmatch("[0-9]{1,8}", sizes[0]) or "Transfer-Encoding" in handler.headers:
        return
    remaining = min(int(sizes[0]), 13 * 1024 * 1024)
    deadline = time.monotonic() + 0.5
    try:
        handler.wfile.flush()
        while remaining:
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                break
            handler.connection.settimeout(timeout)
            chunk = handler.rfile.read1(min(remaining, 65536))
            if not chunk:
                break
            remaining -= len(chunk)
    except OSError:
        pass


def _gzip_allowed(headers):
    for value in headers.get_all("Accept-Encoding", []):
        for item in value.lower().split(","):
            option = re.fullmatch(r"gzip(?:\s*;\s*q\s*=\s*(0(?:\.\d{0,3})?|1(?:\.0{0,3})?))?", item.strip())
            if option and (option[1] is None or float(option[1]) > 0):
                return True
    return False


class PublicError(ValueError):
    """An explicit operator message without internal or provider details."""


class Conflict(PublicError):
    """A stale form must be reloaded before saving."""


def make_server(panel, access, *, port=8791, mobile_origin="", static=STATIC, relay=None, control=None):
    if relay is not None:
        mobile_origin = relay.origin
    audience = "phone" if mobile_origin else "mac"

    class Handler(BaseHTTPRequestHandler):
        server_version = "Console"
        sys_version = ""
        reading_body = False
        timeout = 8

        def log_message(self, *args):
            pass

        def reply(self, data, status=200, mime="application/json"):
            raw = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
            self.send_response(status)
            rejected = status >= 400 and self.command in ("POST", "PATCH") and not self.reading_body
            if rejected:
                self.send_header("Connection", "close")
            # Only the allowlisted, public UI files have a compressed representation.
            if self.command == "GET" and self.path in ASSETS and status == 200:
                self.send_header("Vary", "Accept-Encoding")
                if _gzip_allowed(self.headers):
                    raw = gzip.compress(raw, compresslevel=5, mtime=0)
                    self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "default-src 'self'; base-uri 'none'; form-action 'self'; "
                             "frame-ancestors 'none'; object-src 'none'; style-src 'self' 'unsafe-inline'; "
                             "img-src 'self' data:; media-src 'self' data: blob:")
            self.end_headers()
            self.wfile.write(raw)
            if rejected:
                _drain_rejected_upload(self)

        def allowed(self, write=False):
            origin = mobile_origin or f"http://127.0.0.1:{self.server.server_port}"
            if self.headers.get_all("Host") != [origin.split("//")[1]]:
                return False
            if write and self.headers.get_all("Origin") != [origin]:
                return False
            return True

        def do_GET(self):
            if control and self.path.startswith("/v3/"):
                return control.serve(self, panel, access, audience)
            if not self.allowed() or self.path not in ASSETS:
                return self.reply({}, 404)
            file, mime = ASSETS[self.path]
            path = static / file
            if path.is_symlink() or not path.is_file():
                return self.reply({}, 404)
            bundles = control.BUNDLES if control else {
                "/online.js": ("online.js", "online-records.js", "online-controls.js", "online-system.js")
            }
            if self.path in bundles:
                # Resolve all parts against one release, including during a static switch.
                root = static.resolve(strict=True)
                parts = [root / n for n in bundles[self.path]]
                if any(p.is_symlink() or not p.is_file() for p in parts):
                    return self.reply({}, 404)
                separator = b"\n;\n" if self.path.endswith(".js") else b"\n"
                content = separator.join(p.read_bytes() for p in parts)
            else:
                content = path.read_bytes()
            if self.path == "/":
                content = content.replace(b"<html ", f'<html data-online="{audience}" '.encode(), 1)
                content = content.replace(b"</head>", b'<link rel="stylesheet" href="/online.css">'
                                          b'<script defer src="/online.js"></script></head>', 1)
                content = content.replace("本机控制台".encode(), "线上控制台".encode())
                content = content.replace("本机管理服务".encode(), "线上管理服务".encode())
                content = content.replace("127.0.0.1 · 8790".encode(), "正在连接线上服务".encode())
            self.reply(content, mime=mime)

        if control:
            def do_PATCH(self):
                return control.serve(self, panel, access, audience)

        def do_POST(self):
            if control and self.path not in ("/api/login", "/api/exit"):
                return control.serve(self, panel, access, audience)
            if not self.allowed(True):
                return self.reply({"error": "管理地址无效"}, 403)
            if not re.fullmatch(r"/api/[A-Za-z][A-Za-z0-9_-]{0,47}", self.path):
                return self.reply({}, 404)
            action = self.path[5:]
            auth = self.headers.get_all("Authorization", [])
            token = auth[0][7:] if len(auth) == 1 and auth[0].startswith("Bearer ") else ""
            if action != "login" and not access.valid(token, audience, touch=action != "state"):
                return self.reply({"error": "请重新登录线上控制台"}, 403)
            try:
                lengths = self.headers.get_all("Content-Length", [])
                if (len(lengths) != 1 or "Transfer-Encoding" in self.headers
                        or self.headers.get_content_type() != "application/json"):
                    return self.reply({}, 400)
                size = int(lengths[0])
                limit = {"login": 512, "enroll": 12 * MAX_BODY}.get(action, MAX_BODY)
                if size > limit:
                    return self.reply({}, 413)
                if size < 2:
                    return self.reply({}, 400)
                self.reading_body = True
                args = json.loads(self.rfile.read(size))
                if not isinstance(args, dict):
                    return self.reply({}, 400)
                if action == "login":
                    session = (access.mobile(args.get("code")) if mobile_origin
                               else access.redeem(args.get("ticket"), audience))
                    if session:
                        return self.reply({"token": session})
                    return self.reply({"error": "登录已失效，请使用新的登录凭据"}, 403)
                if action == "exit":
                    access.revoke(token, audience)
                    return self.reply({"ok": True})
                self.reply(panel.dispatch(action, args))
            except BudgetExceeded:
                self.reply({"error": "本次调用超出预算，已拦截"}, 409)
            except Conflict as exc:
                self.reply({"error": str(exc)}, 409)
            except PublicError as exc:
                self.reply({"error": str(exc)}, 400)
            except (ValueError, KeyError, TypeError, RecursionError):
                self.reply({"error": "请检查输入格式和范围"}, 400)
            except Exception:
                self.reply({"error": "线上操作未完成，请稍后重试"}, 503)

    class ManagementServer(ThreadingHTTPServer):
        # Complete the handshake in the request thread so a slow client never
        # blocks accept(), and cap outstanding connections per interface.
        slots = threading.BoundedSemaphore(16)

        def verify_request(self, request, client_address):
            return relay is None or client_address[0] == relay.peer

        def process_request(self, request, client_address):
            if not self.slots.acquire(blocking=False):
                self.shutdown_request(request)
                return
            try:
                super().process_request(request, client_address)
            except Exception:
                self.slots.release()
                raise

        def process_request_thread(self, request, client_address):
            try:
                if relay is not None:
                    request.settimeout(5)
                    request = relay.context.wrap_socket(request, server_side=True)
                    if request.getpeercert(binary_form=True) != relay.pin:
                        request.close()
                        return
                super().process_request_thread(request, client_address)
            except (OSError, ssl.SSLError):
                request.close()
            finally:
                self.slots.release()

        def handle_error(self, request, client_address):
            # Never let a malformed request reach stderr with its contents.
            pass

    address = (relay.bind, relay.port) if relay else ("127.0.0.1", port)
    return ManagementServer(address, Handler)
