"""Optional private-overlay bridge for a guest VM. No chat credentials or local worker.

The browser side is private IPv4 over the existing encrypted overlay. The guest
side uses mutual TLS with pinned leaf certificates. Only the console protocol is
forwarded. Windows Service Control Manager owns this small foreground program.
"""
from __future__ import annotations

from contextlib import closing
from http.client import HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address, ip_network
import json
import os
from pathlib import Path
import re
import socket
import ssl
import threading
import time

MAX_RESPONSE = 16 * 1024 * 1024
STATIC = ("/", "/app.js", "/online.js", "/style.css", "/online.css")
PRIVATE = tuple(map(ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
RESPONSE_HEADERS = ("Content-Type", "Content-Security-Policy", "Cache-Control", "Referrer-Policy",
                    "X-Content-Type-Options", "X-Frame-Options")
SERVICE = "WeChatAgentConsoleBridge"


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


def _overlay(ip):
    return not ip.is_private and not ip.is_global and not ip.is_multicast


def _config(home):
    cfg = json.loads((home / "bridge.json").read_text("utf-8"))
    if not isinstance(cfg, dict) or set(cfg) != {"bind", "port", "server", "server_port"}:
        raise ValueError("Invalid endpoints")
    bind, server = IPv4Address(cfg["bind"]), IPv4Address(cfg["server"])
    if not (bind.is_loopback and server.is_loopback or _overlay(bind) and any(server in n for n in PRIVATE)):
        raise ValueError("Private bridge addresses required")
    for key in ("port", "server_port"):
        if type(cfg[key]) is not int or not 1024 <= cfg[key] <= 65535:
            raise ValueError("Unsupported port")
    return bind, cfg["port"], server, cfg["server_port"]


def make_bridge(home):
    bind, port, server, server_port = _config(home)
    host = f"{bind}:{port}"
    origin = "http://" + host
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_verify_locations(cafile=str(home / "server.pem"))
    ctx.load_cert_chain(home / "bridge.pem", home / "bridge.key")
    pin = ssl.PEM_cert_to_DER_cert((home / "server.pem").read_text("ascii"))

    class Handler(BaseHTTPRequestHandler):
        timeout = 15
        server_version = "PrivateConsole"
        sys_version = ""
        reading_body = False

        def log_message(self, *args):
            pass

        def fail(self, status):
            raw = '{"error":"线上控制台暂不可用"}'.encode()
            self.send_response(status)
            rejected = status >= 400 and self.command == "POST" and not self.reading_body
            if rejected:
                self.send_header("Connection", "close")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            if rejected:
                _drain_rejected_upload(self)

        def handle_request(self):
            headers = {"Host": host}
            if self.headers.get_all("Host") != [host] or "Transfer-Encoding" in self.headers:
                return self.fail(403)
            body = None
            if self.command == "POST":
                if not re.fullmatch("/api/[A-Za-z][A-Za-z0-9_-]{0,47}", self.path):
                    return self.fail(404)
                if self.headers.get_all("Origin") != [origin]:
                    return self.fail(403)
                sizes = self.headers.get_all("Content-Length", [])
                if (self.headers.get_content_type() != "application/json" or len(sizes) != 1
                        or not re.fullmatch("[0-9]{1,8}", sizes[0])):
                    return self.fail(400)
                size = int(sizes[0])
                limit = {"/api/login":512, "/api/enroll":12*1024*1024}.get(self.path, 1024*1024)
                if not 2 <= size <= limit:
                    return self.fail(413)
                if self.path != "/api/login":
                    auth = self.headers.get_all("Authorization", [])
                    if len(auth) != 1 or not re.fullmatch("Bearer [A-Za-z0-9_-]{43}", auth[0]):
                        return self.fail(403)
                    headers["Authorization"] = auth[0]
                headers.update({"Origin":origin, "Content-Type":"application/json"})
                self.reading_body = True
                body = self.rfile.read(size)
                if len(body) != size:
                    return self.fail(400)
            elif self.path not in STATIC:
                return self.fail(404)
            else:
                encoding = ", ".join(self.headers.get_all("Accept-Encoding", []))
                if re.fullmatch(r"[a-zA-Z0-9 ,.*;=_-]{1,256}", encoding):
                    headers["Accept-Encoding"] = encoding
            try:
                with closing(HTTPSConnection(str(server), server_port, timeout=5, context=ctx)) as conn:
                    conn.connect()
                    if conn.sock.getpeercert(binary_form=True) != pin:
                        return self.fail(503)
                    conn.sock.settimeout(95)
                    conn.request(self.command, self.path, body=body, headers=headers)
                    response = conn.getresponse()
                    data = response.read(MAX_RESPONSE + 1)
                    if len(data) > MAX_RESPONSE:
                        return self.fail(502)
                    fields = RESPONSE_HEADERS + (("Content-Encoding", "Vary") if self.command == "GET" else ())
                    copied = {k:response.getheader(k) for k in fields}
            except (OSError, HTTPException, ValueError):
                return self.fail(503)
            self.send_response(response.status)
            for name, value in copied.items():
                if value:
                    self.send_header(name, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = handle_request

    class Bridge(ThreadingHTTPServer):
        allow_reuse_address = os.name != "nt"
        slots = threading.BoundedSemaphore(12)

        def server_bind(self):
            if os.name == "nt":
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

        def verify_request(self, request, address):
            peer = IPv4Address(address[0])
            return peer.is_loopback if bind.is_loopback else _overlay(peer)

        def process_request(self, request, address):
            if not self.slots.acquire(blocking=False):
                self.shutdown_request(request)
                return
            try:
                super().process_request(request, address)
            except Exception:
                self.slots.release()
                raise

        def process_request_thread(self, request, address):
            try:
                super().process_request_thread(request, address)
            finally:
                self.slots.release()

        def handle_error(self, request, address):
            pass

    return Bridge((str(bind), port), Handler)


def windows_service(home):
    import servicemanager
    import win32service
    import win32serviceutil

    class ConsoleBridge(win32serviceutil.ServiceFramework):
        _svc_name_ = SERVICE
        _svc_display_name_ = "WeChat Agent private console bridge"

        def __init__(self, args):
            super().__init__(args)
            self.shutdown = threading.Event()

        def SvcStop(self):
            self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
            self.shutdown.set()

        def SvcDoRun(self):
            while not self.shutdown.is_set():
                try:
                    with make_bridge(home) as bridge:
                        bridge.timeout = 0.5
                        while not self.shutdown.is_set():
                            bridge.handle_request()
                except OSError as exc:
                    # The overlay interface can come up after SCM starts us.
                    if getattr(exc, "winerror", None) != 10049:
                        raise
                    self.shutdown.wait(5)

    servicemanager.Initialize()
    servicemanager.PrepareToHostSingle(ConsoleBridge)
    servicemanager.StartServiceCtrlDispatcher()


if __name__ == "__main__":
    windows_service(Path(__file__).resolve().parent)
