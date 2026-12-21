"""Role-scoped sticker management. No paths, file names, full images or raw event keys on the wire."""
from base64 import b64encode
from io import BytesIO

from ..context import conversation
from ..contracts import Rejected, digest
from ..media import library as media
from ..media import stickers
from ..persistence.storage import capabilities
from . import management


def can_add(db, operator, s):
    return (operator.permits(s, "stickers") and operator.permits(s, "history") and media.enabled(db, s)
            and (operator.owner or "media.read" in capabilities(db, s, operator.actor)))


def listing(db, operator, s):
    operator.require(s, "stickers")
    return {"role": conversation.persona(db, s)["name"], "labels": list(stickers.collection(db, s)),
            "can_add": can_add(db, operator, s)}


def _select(db, operator, s, args):
    if not can_add(db, operator, s):
        raise Rejected("unavailable")
    row = management.get_scope(db, operator, s)
    if not row["enabled"] or type(args["seq"]) is not int:
        raise Rejected("unavailable")
    event = db.execute("SELECT key FROM events WHERE s=? AND seq=? AND NOT excluded", (s, args["seq"])).fetchone()
    if not event:
        raise Rejected("unavailable")
    expected = stickers.source(db, s, event[0], args["ordinal"])
    proof = digest(operator.device, s, management.revision(db, row), args["seq"], args["ordinal"], expected)
    return event[0], expected, proof


def thumbnail(store, sessions, token, audience, s, args):
    if set(args) != {"request_id","seq","ordinal"}:
        raise Rejected("invalid_request")
    with store.read() as db:
        operator = sessions.authority(db, token, audience)
        _, (_, sha), proof = _select(db, operator, s, args)
    try:
        from PIL import Image, ImageOps
        payload = media.load(store.root, s, sha)
        with Image.open(BytesIO(payload), formats=tuple(media.FORMAT)) as frame:
            frame.thumbnail((256, 256))
            picture = ImageOps.exif_transpose(frame).convert("RGBA")
            picture.info.clear()
            buf = BytesIO()
            picture.save(buf, format="PNG")
        return {"image": b64encode(buf.getvalue()).decode("ascii"), "proof": proof}
    except (ImportError, OSError, ValueError):
        raise Rejected("sticker_unavailable") from None


def confirm(db, operator, s, args, prepared):
    _, _, proof = _select(db, operator, s, args)
    if proof != prepared["proof"]:
        raise Rejected("access_changed")
    return prepared


def change(db, operator, row, args):
    s = row["s"]
    operator.require(s, "stickers")
    base = {"action", "request_id", "revision", "label"}
    if not row["enabled"]:
        raise Rejected("unavailable")
    if args.get("action") == "remove" and set(args) == base:
        if not stickers.remove(db, s, args["label"]):
            raise Rejected("sticker_unavailable")
    elif args.get("action") == "save" and set(args) == base | {"seq", "ordinal", "proof"}:
        event, expected, proof = _select(db, operator, s, args)
        if args["proof"] != proof:
            raise Rejected("access_changed")
        stickers.attach(db, s, args["label"], event, args["ordinal"], expected)
    else:
        raise Rejected("invalid_request")
