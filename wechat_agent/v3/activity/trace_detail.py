"""Diagnostic dimensions only. Never serialize a request, exception or free-form window title."""
from __future__ import annotations

import re

from ..contracts import encode
from ..policy.egress import SENSITIVE, redact
from .diagnostic_codes import CODES, DELIVERY_CAUSES, TOOLS

MEDIA_REASONS = frozenset({
    "offscreen", "ambiguous", "not_downloaded", "too_large", "invalid_file", "cancelled",
    "timeout", "unavailable", "target_changed", "wrong_account", "stale_preview", "busy", "policy_denied",
})
_FAST = {
    "actor": {"fast_ds"},
    "route": {"bind_media", "interrupt", "participation", "fallback", "status", "delivery"},
    "kind": {"video", "image", "file", "voice", "forward_bundle"},
    "decision": {"amend", "after", "cancel", "independent", "clarify", "status", "bind", "none",
                 "silent", "speak", "lookup", "worded", "local", "invalid"},
}
_LAYOUTS = {"auto", "bundle", "direct"}
_FALLBACK = set(DELIVERY_CAUSES) | {"device_fallback"}


def foreground(kind, title=""):
    if kind == "#32770":
        return kind + (":" + title if title in {"保存", "另存为", "Save", "Save As", "打开", "Open"} else "")
    if re.fullmatch(r"Qt\d{1,6}QWindow(?:Icon|ToolSaveBits)", kind):
        return kind + (":图片和视频" if title == "图片和视频" else "")
    return kind if kind in {"mmui::MainWindow", "mmui::PreviewWindow", "mmui::XMenu", "mmui::XPopover",
                            "Chrome_WidgetWin_1", "CabinetWClass", "Shell_TrayWnd", "other"} else "other"


def foreground_label(value):
    return foreground(value) if value.startswith("mmui::") else foreground(*value.split(":", 1))


def _dimension(name, value):
    if type(value) is int:
        if name == "http_status":
            return value if 100 <= value < 600 else None
        counters = {"ms", "step", "revision", "ordinal", "part", "attempt", "bytes", "event_seq"}
        return value if name in counters and 0 <= value < 2**53 else None
    if not isinstance(value, str) or len(value) > 150 or redact(value) != value or SENSITIVE.search(value):
        return None
    if value in _FAST.get(name, ()):
        return value
    if name in ("requested_layout", "actual_layout") and value in _LAYOUTS:
        return value
    if name == "fallback_reason" and (not value or set(value.split(",")) <= _FALLBACK):
        return value
    if name == "safe_code" and value in CODES:
        return value
    if (name == "reason" and value in MEDIA_REASONS | CODES) or (name == "tool" and value in TOOLS):
        return value
    if name == "fg":
        return foreground_label(value)
    if re.search(r"(?i)cookie|secret|token|password|api[_-]?key|bearer|sk-|wxid_|[a-z0-9]{28}", value):
        return None
    if name in ("model", "provider"):
        return value if re.fullmatch(r"[A-Za-z0-9][\w./:-]{0,79}", value, re.ASCII) else None
    if name == "host" and re.fullmatch(r"(?:[a-z0-9-]{1,32}\.)+[a-z]{2,20}", value):
        labels = value.split(".")
        suffix = 3 if labels[-2] in {"com", "co", "org", "net", "gov", "edu"} and len(labels[-1]) == 2 else 2
        if len(labels) > suffix and labels[-suffix-1] in {"www", "api", "mp", "m", "v"}:
            suffix += 1
        return ".".join(labels[-suffix:])
    return None


def packed(detail):
    if isinstance(detail, str):
        detail = {"fg": detail[3:]} if detail.startswith("fg=") else {"reason": detail}
    if not isinstance(detail, dict):
        return ""
    fields = {}
    for key, value in detail.items():
        if (safe := _dimension(key, value)) is not None:
            fields[key] = safe
            if len(encode(fields).encode()) > 512:
                del fields[key]
    return encode(fields)
