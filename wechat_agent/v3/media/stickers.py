"""Approved, role-local static stickers. The client never chooses an on-disk source."""
from __future__ import annotations

from io import BytesIO

from ..context import conversation
from ..contracts import Rejected, identifier
from ..persistence.runtime import check_lease
from ..persistence.storage import invalidate
from ..reporting.reports import clean
from ..workspace.assets import render_image
from . import library as media

LIMIT = 32


def collection(db, s):
    role = conversation.persona(db, s)["name"]
    return {row["label"]: row["sha"] for row in db.execute(
        "SELECT k.label,m.sha FROM stickers k JOIN events e ON k.s=e.s AND k.event=e.key "
        "JOIN media m ON m.s=k.s AND m.event=k.event AND m.ordinal=k.ordinal "
        "JOIN media_policy p ON p.s=k.s AND p.enabled "
        "WHERE k.s=? AND k.role_name=? AND m.state='ready' AND NOT e.excluded ORDER BY k.label",
        (s, role),
    )}


def source(db, s, event, ordinal):
    if type(ordinal) is not int or not 1 <= ordinal <= 24:
        raise Rejected("invalid_sticker")
    row = db.execute(
        "SELECT m.sha FROM events e JOIN media m ON e.s=m.s AND e.key=m.event "
        "WHERE e.s=? AND e.key=? AND m.ordinal=? AND m.state='ready' AND NOT e.excluded",
        (s, identifier(event), ordinal),
    ).fetchone()
    if not row or not media.enabled(db, s):
        raise Rejected("sticker_unavailable")
    return conversation.persona(db, s)["name"], row[0]


def attach(db, s, label, event, ordinal, expected):
    if clean(identifier(label), 24) != label or any(c in label for c in "/\\:＠@"):
        raise Rejected("invalid_sticker")
    if source(db, s, event, ordinal) != expected:
        raise Rejected("access_changed")
    current = collection(db, s)
    if label not in current and len(current) >= LIMIT:
        raise Rejected("sticker_limit")
    if db.execute(
        "INSERT INTO stickers VALUES(?,?,?,?,?) ON CONFLICT(s,role_name,label) DO UPDATE "
        "SET event=excluded.event,ordinal=excluded.ordinal WHERE event!=excluded.event OR ordinal!=excluded.ordinal",
        (s, expected[0], label, event, ordinal),
    ).rowcount:
        invalidate(db, s)


def save(app, scope, label, event, ordinal):
    s = scope.key
    with app.store.read() as db:
        expected = source(db, s, event, ordinal)
    media.load(app.store.root, s, expected[1])
    with app.store.write() as db:
        attach(db, s, label, event, ordinal, expected)


def remove(db, s, label):
    name = conversation.persona(db, s)["name"]
    removed = db.execute("DELETE FROM stickers WHERE s=? AND role_name=? AND label=?", (s, name, identifier(label)))
    if removed.rowcount:
        invalidate(db, s)
        return True
    return False


def read(app, run, args):
    with app.store.read() as db:
        check_lease(db, run, app.clock())
        entries = collection(db, run["s"])
    if args == {"action": "stickers"}:
        return ("可用表情有 " + "、".join(entries) if entries else "这个角色在这里还没有可用的表情。"), ""
    if (set(args) != {"action", "label"} or not isinstance(args["label"], str)
            or args["label"] not in entries):
        raise Rejected("sticker_unavailable")
    from PIL import Image, ImageOps
    payload = media.load(app.store.root, run["s"], entries[args["label"]])
    with Image.open(BytesIO(payload), formats=tuple(media.FORMAT)) as original:
        original.thumbnail((512, 512))
        frame = ImageOps.exif_transpose(original).convert("RGBA")
        frame.info.clear()
        buf = BytesIO()
        frame.save(buf, format="PNG")
    return "这张表情暂时无法发送。", render_image(app.store.root, buf.getvalue(), sticker=True)
