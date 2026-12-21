"""Cross-check sealed, acknowledged attempts against an idle device. Never infer or update status."""

import sqlite3
from pathlib import Path

from adapters.windows_wechat.v3.desktop import _matches_payload, _own
from adapters.windows_wechat.v3.inbound import check_account
from adapters.windows_wechat.v3.messages import numeric, source_key

from .. import backup
from ..contracts import Rejected, digest
from ..delivery.device import Payload
from ..workspace import assets
from .device_log import _drained


def _packet(root, scope, record):
    kind, name = record["kind"], record["asset"]
    payload = {"text": record["text"], "png": b""}
    if kind == "text" and (name or not record["text"]):
        raise Rejected("invalid_packet")
    try:
        if kind == "image":
            payload["png"] = assets.load_image(root, name)
        elif kind == "video":
            assets.video_info(root, name)
            payload["video"] = root / name
        elif kind == "voice":
            payload["wav"] = assets.load_voice(root, name)
    except (ValueError, OSError):
        raise Rejected("missing_receipt_asset") from None
    return Payload(scope, record["item"], **payload)


def _receipts(db, device):
    scope = device.scope
    if (
        device.binding != digest(scope.key, device.device)
        or not db.execute(
            "SELECT 1 FROM scopes WHERE s=? AND account=? AND kind=? AND peer=?",
            (scope.key, scope.account, scope.kind, scope.peer),
        ).fetchone()
    ):
        raise Rejected("invalid_binding")
    local = {
        item: (attempt, result, key)
        for item, attempt, result, key in device.db.execute(
            "SELECT s.item,s.attempt,s.result,l.source FROM submissions s LEFT JOIN reply_links l "
            "ON l.b=s.b AND l.item=s.item WHERE s.b=? AND s.acknowledged=1",
            (device.binding,),
        )
    }
    confirmed = {}
    unknown = 0
    for row in db.execute(
        "SELECT a.item,a.id,a.result,o.state,o.current,o.kind,o.asset,o.text,r.received "
        "FROM attempts a JOIN outbox o ON o.s=a.s AND o.id=a.item LEFT JOIN receipts r ON "
        "r.s=a.s AND r.attempt=a.id AND r.result=a.result WHERE a.s=? AND a.device=? AND a.begun IS NOT NULL",
        (scope.key, device.device),
    ):
        attempt, result, source = local.pop(row["item"], (None, None, None))
        if (
            attempt != row["current"]
            or attempt != row["id"]
            or row["received"] is None
            or result != row["result"]
            or result != row["state"]
        ):
            raise Rejected("receipt_mismatch")
        if result == "uncertain" and not source:
            unknown += 1
        elif result == "confirmed" and source and source not in confirmed:
            confirmed[source] = row
        else:
            raise Rejected("receipt_mismatch")
    if local:
        raise Rejected("receipt_mismatch")
    return confirmed, unknown


def audit(frozen, device, chat, *, expected, limit=2048):
    """Count confirmations with matching native proof on this device and report unknowns separately."""
    if type(limit) is not int or not 1 <= limit <= 8192:
        raise Rejected("invalid_device_request")
    scope = device.scope
    check_account(chat, scope)
    stamp = _drained(device)
    with backup.inspect(frozen, expected=expected) as db:
        db.row_factory = sqlite3.Row
        confirmed, unknown = _receipts(db, device)
        rows = chat.get_messages(scope.peer, limit=limit) if confirmed else []
        if rows is None or len(rows) > limit:
            raise Rejected("history_unavailable")
        found = set()
        for row in rows:
            server = numeric(row.get("server_id"))
            if not server or (key := source_key(server)) not in confirmed:
                continue
            if (
                key in found
                or not _own(row, scope.account)
                or not _matches_payload(row, _packet(Path(frozen), scope, confirmed[key]))
            ):
                raise Rejected("native_receipt_mismatch")
            found.add(key)
        if found != confirmed.keys():
            raise Rejected("missing_native_receipt")
    check_account(chat, scope)
    if _drained(device) != stamp:
        raise Rejected("device_changed")
    return {"seal": expected, "confirmed": len(found), "uncertain": unknown}
