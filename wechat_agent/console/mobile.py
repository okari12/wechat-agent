"""A private relay can reach only the device-code login, never the SSH endpoint."""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import os
import ssl
from urllib.parse import urlsplit

PRIVATE = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


@dataclass(frozen=True)
class Relay:
    bind: str
    peer: str
    port: int
    origin: str
    context: ssl.SSLContext
    pin: bytes


def load(home, values):
    if not isinstance(values, dict) or set(values) != {"bind", "peer", "origin", "port"}:
        raise ValueError("Invalid mobile listener")
    addr, peer = (ipaddress.IPv4Address(values[k]) for k in ("bind", "peer"))
    origin = urlsplit(values["origin"])
    target = ipaddress.IPv4Address(origin.hostname)
    port = values["port"]
    local = addr.is_loopback and peer.is_loopback and target.is_loopback
    # ipaddress marks shared IPv4 space as neither private nor global (RFC 6598).
    shared = not target.is_private and not target.is_global and not target.is_multicast
    if (type(port) is not int or not 1024 <= port <= 65535 or not origin.port or origin.port < 1024
            or values["origin"] != f"http://{target}:{origin.port}"
            or not (local or (shared and any(addr in n and peer in n for n in PRIVATE)))):
        raise ValueError("Invalid private endpoint")
    for name in ("server.key", "server.pem", "bridge.pem", "mobile.key"):
        path = home / name
        if not path.is_file() or path.is_symlink() or (os.name != "nt" and name.endswith(".key")
                                                     and path.stat().st_mode & 0o077):
            raise ValueError("Invalid relay trust files")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(home / "server.pem", home / "server.key")
    ctx.load_verify_locations(cafile=str(home / "bridge.pem"))
    ctx.verify_mode = ssl.CERT_REQUIRED
    pin = ssl.PEM_cert_to_DER_cert((home / "bridge.pem").read_text("ascii"))
    return Relay(str(addr), str(peer), port, values["origin"], ctx, pin)
