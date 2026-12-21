"""Console-only transport. The existing private phone relay accepts POST /api/control."""
import json
import re
from urllib.parse import parse_qsl

from ..contracts import Rejected, encode, identity
from .panel import Stale

BUNDLES = {
    "/online.js": ("v3.js", "v3-monitor.js", "v3-forms.js", "v3-schedules.js"),
    "/online.css": ("online.css", "v3.css"),
}
STATUS = {"session_expired":403, "unavailable":404, "request_conflict":409, "stale_revision":409,
          "stale_job":409, "job_busy":409, "duplicate_job":409, "access_changed":409,
          "preview_used":409, "daily_limit":429, "body_too_large":413, "busy":503}


def _unique(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise Rejected("invalid_request")
    return obj


def _arguments(handler):
    headers = handler.headers
    path, _, query = handler.path.partition("?")
    if "Transfer-Encoding" in headers or len(handler.path) > 2048:
        raise Rejected("invalid_request")
    if handler.command == "GET":
        if "Content-Length" in headers:
            raise Rejected("invalid_request")
        args = _unique(parse_qsl(query, keep_blank_values=True, strict_parsing=True, max_num_fields=2))
        if "before" in args:
            if not re.fullmatch(r"[1-9][0-9]{0,18}", args["before"]):
                raise Rejected("invalid_cursor")
            args["before"] = int(args["before"])
        return "GET", path, args
    if not path.startswith("/v3/") and path != "/api/control":
        raise Rejected("unavailable")
    sizes = headers.get_all("Content-Length", [])
    if (query or len(sizes) != 1 or not re.fullmatch("[0-9]{1,8}", sizes[0]) or int(sizes[0]) < 2
            or len(headers.get_all("Content-Type", [])) != 1 or headers.get_content_type() != "application/json"):
        raise Rejected("invalid_request")
    size = int(sizes[0])
    if size > 65536:
        raise Rejected("body_too_large")
    handler.reading_body = True
    raw = handler.rfile.read(size)
    args = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(args, dict) or len(raw) != size:
        raise Rejected("invalid_request")
    encode(args).encode("utf-8")  # reject non-finite values and invalid Unicode before any writes
    if path == "/api/control":
        if (handler.command != "POST" or set(args) != {"method", "path", "args"}
                or args["method"] not in ("GET", "PATCH", "POST") or not isinstance(args["args"], dict)
                or not isinstance(args["path"], str) or len(args["path"]) > 256):
            raise Rejected("invalid_request")
        return args["method"], args["path"], args["args"]
    return handler.command, path, args


def serve(handler, panel, access, audience):
    error = {"request_id": identity()}
    try:
        headers = handler.headers.get_all("Authorization", [])
        token = headers[0][7:] if len(headers) == 1 and headers[0].startswith("Bearer ") else ""
        if not handler.allowed(handler.command != "GET") or not access.valid(token, audience, touch=False):
            raise Rejected("session_expired")
        method, path, args = _arguments(handler)
        passive = method == "GET" and path.startswith("/v3/live/")
        if not passive and not access.valid(token, audience):
            raise Rejected("session_expired")
        result = panel.request(method, path, args, token=token, audience=audience)
    except Rejected as exc:
        code = str(exc)
        error["code"] = code if re.fullmatch("[a-z_]{2,48}", code) else "invalid_request"
        if isinstance(exc, Stale):
            error["revision"] = exc.revision
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
        error["code"] = "invalid_request"
    except Exception:  # noqa: BLE001 - Never expose provider or database errors to the client.
        error["code"] = "busy"
    else:
        return handler.reply(result)
    handler.reply(error, STATUS.get(error["code"], 400))
