"""Bounded, authenticated heartbeat facts. Old senders leave unavailable signals unknown."""
import hashlib
import json
import re
import time

FRESH_SECONDS = 45
PROTOCOLS = (1, 2)
INPUT_STATES = ("sent", "text_input_missing", "text_input_focus", "text_input_draft", "text_input_empty",
                "text_input_changed", "text_window_blocked", "group_msg_unverified")
UPDATE_STATES = ("active", "waiting", "staged", "invalid", "trial", "rolled_back", "incompatible")


def protocol_info(raw):
    # Before negotiation existed there was no field. An explicit bad value
    # must never be downgraded to the one-step protocol.
    version = raw.get("deliveryProtocol", 1)
    compatible = type(version) is int and version in PROTOCOLS
    return {"deliveryProtocol": version if type(version) is int and 0 < version < 10000 else 0,
            "protocolCompatible": compatible}


def _tag(instance):
    if not isinstance(instance, str) or not instance.isalnum() or len(instance) > 64:
        return ""
    return hashlib.sha256(instance.encode("utf-8")).hexdigest()[:12]


def _flags(raw):
    version = str(raw.get("adapterVersion") or "")
    pending = raw.get("pendingReceipts")
    free = raw.get("systemFreeMiB")
    window = raw.get("wechatWindow")
    update = str(raw.get("updateBuild") or "")
    return {
        "adapterVersion": version if re.fullmatch(r"[0-9a-f]{16}", version) else "",
        **protocol_info(raw),
        "updateState": raw.get("updateState") if raw.get("updateState") in UPDATE_STATES else "",
        "updateBuild": update if re.fullmatch("[a-f0-9]{16}", update) else "",
        "textInput": raw.get("textInput") if raw.get("textInput") in INPUT_STATES else "unknown",
        "wechatWindow": window if window in ("enabled", "blocked") else "unknown",
        "systemFreeMiB": free if type(free) is int and 0 <= free < 2**32 else None,
        "pendingReceipts": pending if type(pending) is int and 0 <= pending <= 10_000_000 else None,
        "wechatLogin": raw.get("wechatLogin") if raw.get("wechatLogin") in ("online", "offline") else "unknown",
        "listenerActive": raw.get("listenerActive") if type(raw.get("listenerActive")) is bool else None,
        "desktopState": "available" if raw.get("desktopState") == "available" else "unknown",
        "receivingPaused": raw.get("receivingPaused") is True,
    }


def record_status(conn, raw, now):
    conn.execute("INSERT OR REPLACE INTO kv_state(key,value,updated_at) VALUES('adapter:status',?,?)",
                 (json.dumps(dict(_flags(raw), instanceTag=_tag(raw.get("instanceId")))), now))


def read_status(conn, *, now=None):
    now = time.time() if now is None else now
    row = conn.execute("SELECT value,updated_at FROM kv_state WHERE key='adapter:status'").fetchone()
    raw = {}
    if row:
        try:
            raw = json.loads(row[0])
        except (TypeError, ValueError):
            pass
    if not isinstance(raw, dict):
        raw = {}
    data = _flags(raw)
    tag = raw.get("instanceTag")
    data["instanceTag"] = tag if isinstance(tag, str) and re.fullmatch("[0-9a-f]{12}", tag) else ""
    fresh = bool(row and 0 <= now - row[1] <= FRESH_SECONDS)
    if not fresh:
        data.update(wechatLogin="unknown", desktopState="unknown", listenerActive=None, textInput="unknown",
                    wechatWindow="unknown", systemFreeMiB=None)
    return dict(data, fresh=fresh, lastHeartbeat=row[1] if row else None)


def sender_blocked(conn, instance_id, now):
    """Gate new work only. A sender must still be able to settle a delivery."""
    if claims_paused(conn, now):
        return True
    state = read_status(conn, now=now)
    if not state["protocolCompatible"] or state["updateState"] == "trial":
        return True
    if not state["fresh"]:
        return False
    if state["wechatLogin"] == "offline" or state["receivingPaused"] or state["wechatWindow"] == "blocked":
        return True
    return bool(state["instanceTag"] and state["instanceTag"] != _tag(instance_id))


def pause_claims(db, seconds):
    """Local maintenance only. Always self-expire even if the deploy client disconnects."""
    now = time.time()
    with db.transaction() as conn:
        conn.execute("INSERT OR REPLACE INTO kv_state(key,value,updated_at) VALUES('delivery:pause',?,?)",
                     (str(now + min(max(seconds, 0), 300)), now))


def claims_paused(conn, now):
    return bool(conn.execute("SELECT 1 FROM kv_state WHERE key='delivery:pause' AND CAST(value AS REAL)>?",
                             (now,)).fetchone())
