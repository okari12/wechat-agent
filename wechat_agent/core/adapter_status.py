"""Bounded, authenticated heartbeat facts. Old senders leave unavailable signals unknown."""
import json
import re
import time

FRESH_SECONDS = 45


def _flags(raw):
    version = str(raw.get("adapterVersion") or "")
    pending = raw.get("pendingReceipts")
    return {
        "adapterVersion": version if re.fullmatch(r"[0-9a-f]{16}", version) else "",
        "deliveryProtocol": 2 if raw.get("deliveryProtocol") == 2 else 1,
        "pendingReceipts": pending if type(pending) is int and 0 <= pending <= 10_000_000 else None,
        "wechatLogin": raw.get("wechatLogin") if raw.get("wechatLogin") in ("online", "offline") else "unknown",
        "listenerActive": raw.get("listenerActive") if type(raw.get("listenerActive")) is bool else None,
        "desktopState": "available" if raw.get("desktopState") == "available" else "unknown",
        "receivingPaused": raw.get("receivingPaused") is True,
    }


def record_status(conn, raw, now):
    conn.execute("INSERT OR REPLACE INTO kv_state(key,value,updated_at) VALUES('adapter:status',?,?)",
                 (json.dumps(_flags(raw)), now))


def read_status(conn, *, now=None):
    now = time.time() if now is None else now
    row = conn.execute("SELECT value,updated_at FROM kv_state WHERE key='adapter:status'").fetchone()
    raw = {}
    if row:
        try:
            raw = json.loads(row[0])
        except (TypeError, ValueError):
            pass
    data = _flags(raw if isinstance(raw, dict) else {})
    fresh = bool(row and 0 <= now - row[1] <= FRESH_SECONDS)
    if not fresh:
        data.update(wechatLogin="unknown", desktopState="unknown", listenerActive=None)
    return dict(data, fresh=fresh, lastHeartbeat=row[1] if row else None)


def pause_claims(db, seconds):
    """Local maintenance only. Always self-expire even if the deploy client disconnects."""
    now = time.time()
    with db.transaction() as conn:
        conn.execute("INSERT OR REPLACE INTO kv_state(key,value,updated_at) VALUES('delivery:pause',?,?)",
                     (str(now + min(max(seconds, 0), 300)), now))


def claims_paused(conn, now):
    return bool(conn.execute("SELECT 1 FROM kv_state WHERE key='delivery:pause' AND CAST(value AS REAL)>?",
                             (now,)).fetchone())
