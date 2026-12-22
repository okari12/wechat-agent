"""Small MCP client. The remote peer supplies evidence only, never prompts or authority."""

from __future__ import annotations

import binascii
import subprocess
from base64 import b64decode, b64encode
from dataclasses import dataclass

import httpx

from ..contracts import Rejected, encode, parse
from ..documents import formats
from ..execution.tools import _issue
from ..policy import egress
from ..web.http import Unsafe, remaining
from .transport import MAX_BODY, MAX_META, Fault, connection

VERSION = "2025-06-18"
_VERSIONS = {"2024-11-05", "2025-03-26", VERSION, "2025-11-25"}
_FILES = {v: k for k, v in formats.MIME.items()} | {"image/png": "png", "image/jpeg": "jpg"}
MAX_TEXT = 1800
MAX_PARTS = 3


@dataclass(frozen=True, repr=False)
class Answer:
    code: str
    text: str = ""
    files: tuple = ()
    clipped: bool = False


def _message(method, params, index=None):
    body = {"jsonrpc": "2.0", "method": method, "params": params}
    if index is not None:
        body["id"] = index
    return encode(body).encode()


def _rpc(peer, index, method, params, limit=MAX_META):
    raw = peer.exchange(_message(method, params, index), limit)
    msg = parse(raw.decode(), max_chars=limit)
    if msg.get("jsonrpc") != "2.0" or type(msg.get("id")) is not int or msg["id"] != index:
        raise Fault("mcp_protocol")
    if "error" in msg:
        raise Fault("mcp_error")
    result = msg.get("result")
    if not isinstance(result, dict) or "method" in msg:
        raise Fault("mcp_protocol")
    return result


def _accepts(field, expected):
    # Optional scalars are commonly advertised as a union with null. We omit null at dispatch.
    if "anyOf" in field:
        variants = field["anyOf"]
        if not isinstance(variants, list) or len(variants) != 2:
            return False
        types = [v.get("type") for v in variants]
    else:
        types = field.get("type")
    return types == expected or isinstance(types, list) and len(types) == 2 and set(types) == {expected, "null"}


def _compatible(route, info, args):
    """Require the advertised contract to admit the pinned subset. Discard all peer prose."""
    definition = info["inputSchema"]
    props, required = definition.get("properties", {}), definition.get("required", [])
    fields = route.params["properties"]
    if (definition.get("type") != "object" or not isinstance(props, dict) or not isinstance(required, list)
            or len(props) > 32 or set(required) - set(route.params["required"])
            or set(fields) - props.keys() or set(required) - args.keys()):
        return False
    if route.read_only and info.get("annotations", {}).get("readOnlyHint", True) is not True:
        return False
    for key, expected in fields.items():
        actual = props[key]
        if not _accepts(actual, expected["type"]):
            return False
        if key in args and "enum" in actual and (not isinstance(actual["enum"], list) or args[key] not in actual["enum"]):
            return False
    return True


def _open(peer, route, args):
    initial = _rpc(peer, 1, "initialize", {
        "protocolVersion": VERSION, "capabilities": {}, "clientInfo": {"name": "wechat-v3", "version": "1"},
    })
    caps = initial.get("capabilities", {})
    if initial.get("protocolVersion") not in _VERSIONS or not isinstance(caps.get("tools"), dict):
        raise Fault("mcp_protocol")
    peer.version = initial["protocolVersion"]
    peer.exchange(_message("notifications/initialized", {}), 0)
    params = {}
    for index in range(2, 5):
        result = _rpc(peer, index, "tools/list", params)
        entries = result["tools"]
        if not isinstance(entries, list) or len(entries) > 128:
            raise Fault("mcp_protocol")
        matches = [info for info in entries if info.get("name") == route.remote]
        if matches:
            if len(matches) != 1 or not _compatible(route, matches[0], args):
                raise Fault("mcp_protocol")
            return
        cursor = result.get("nextCursor")
        if not isinstance(cursor, str) or not 0 < len(cursor) <= 256:
            break
        params = {"cursor": cursor}
    raise Fault("service_unavailable")


def reject_secrets(value, secrets):
    """Fail closed even for bare echoed credentials that generic pattern matching cannot identify."""
    for secret in secrets:
        if not secret:
            continue
        raw = secret.encode()
        if raw in value or b64encode(raw) in value:
            raise Fault("policy_denied")


def _project(data, secrets):
    if data.get("isError", False) is not False:
        raise Fault("mcp_error")
    blocks = data["content"]
    if not isinstance(blocks, list) or len(blocks) > 16:
        raise Fault("mcp_protocol")
    text, files = [], []
    for block in blocks:
        kind = block["type"]
        part = block["resource"] if kind == "resource" else block
        if kind == "text" or kind == "resource" and "text" in part:
            text.append(part["text"])
        elif kind in ("image", "resource", "file"):
            mime = part["mimeType"]
            if mime not in _FILES or len(files) >= MAX_PARTS or kind == "image" and not mime.startswith("image/"):
                raise Fault("media_unavailable")
            raw = b64decode(part["blob" if kind == "resource" else "data"], validate=True)
            if not 0 < len(raw) <= formats.MAX_BYTES:
                raise Fault("media_too_large")
            reject_secrets(raw, secrets)
            files.append((_FILES[mime], raw))
        # Never resolve a URI, resource link, embedded prompt, or arbitrary structuredContent.
    joined = "\n".join(text)
    reject_secrets(joined.encode(), secrets)
    if len(joined.encode()) > MAX_META:
        raise Fault("media_too_large")
    clean = " ".join("".join(c if c.isprintable() else " " for c in joined).split())
    reject_secrets(egress.normalized(clean).encode(), secrets)
    reject_secrets("".join(clean.split()).encode(), secrets)
    clipped = len(clean) > MAX_TEXT
    # Avoid scanning an arbitrarily long token with pattern-based redaction.
    clean = egress.redact(clean[:MAX_TEXT + 256])
    if not clean and not files:
        return Answer("empty_result")
    return Answer("ok", clean[:MAX_TEXT], tuple(files), clipped or len(clean) > MAX_TEXT)


def call(route, args, timeout, guard, *, boundary):
    """One initialize/list/call session. Never replay a call after an ambiguous write."""
    try:
        outgoing(route, args, boundary)
    except Rejected as exc:
        return Answer(str(exc))
    sent = False
    try:
        guard()
        with connection(route.server, timeout) as peer:
            _open(peer, route, args)
            guard()
            remaining(peer.end)
            sent = True
            result = _rpc(peer, 5, "tools/call", {"name": route.remote, "arguments": args}, MAX_BODY)
            secrets = (*route.server.secrets, getattr(peer, "session", ""))
            answer = _project(result, secrets)
            guard()
            remaining(peer.end)
            return answer
    except Fault as exc:
        code = str(exc)
    except Unsafe:
        code = "policy_denied"
    except (TimeoutError, httpx.TimeoutException, subprocess.TimeoutExpired):
        code = "read_timeout"
    except (OSError, httpx.HTTPError, subprocess.SubprocessError):
        code = "service_unavailable"
    except (ValueError, KeyError, AttributeError, TypeError, RecursionError, binascii.Error):
        code = "mcp_protocol"
    return Answer("result_unknown" if sent and not route.read_only else code)


def outgoing(route, args, boundary):
    # Local proposals and confirmed executions must satisfy the same pinned schema as direct reads.
    if not isinstance(args, dict) or _issue(route.params, args):
        raise Rejected("invalid_arguments")
    if not boundary.search:
        raise Rejected("permission_denied")
    try:
        values = []
        for value in args.values():
            if type(value) is bool:
                continue
            if isinstance(value, str) and not value.isprintable():
                raise Fault("policy_denied")
            token = boundary.release(str(value))
            reject_secrets(token.encode(), route.server.secrets)
            values.append(token)
        # Also reject a sensitive value split over several otherwise innocuous arguments.
        if values:
            joined = "".join(values)
            reject_secrets(joined.encode(), route.server.secrets)
            opaque = len(joined) in (32, 64) and all(c in "0123456789abcdef" for c in joined.lower())
            if opaque or egress.SENSITIVE.search(joined) or egress._contains_private(joined, boundary.withheld):
                raise Fault("policy_denied")
    except (Fault, Rejected):
        raise Rejected("policy_denied") from None
