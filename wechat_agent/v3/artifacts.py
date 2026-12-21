"""Local, expiring references for material. No tool receives a host file path."""

from __future__ import annotations

from hashlib import sha256

from . import assets
from .contracts import Rejected, identity
from .documents.formats import MIME
from .runtime import check_lease
from .storage import valid

TTL = 15 * 60_000


def lookup(db, run, now, *, handle=None, asset=None):
    s = run["s"]
    row = db.execute(
        "SELECT a.*,h.handle FROM artifacts a LEFT JOIN read_handles h ON h.s=a.s AND h.asset=a.id "
        "AND h.run=? AND h.revision=? WHERE a.s=? AND a.expires>? AND "
        "((? IS NOT NULL AND h.handle=?) OR (? IS NOT NULL AND a.id=?))",
        (run["id"], run["revision"], s, now, handle, handle, asset, asset),
    ).fetchone()
    if not row:
        raise Rejected("invalid_asset")
    source = db.execute(
        "SELECT * FROM runs WHERE s=? AND id=? AND revision=?", (s, row["run"], row["revision"])
    ).fetchone()
    if (
        not source
        or source["actor"] != run["actor"]
        or not valid(db, source)
        or source["id"] != run["id"]
        and source["state"] != "committed"
    ):
        raise Rejected("invalid_asset")
    return row


def restored(turn, run, selected):
    """Check saved ownership, expiry and bytes before accepting an earlier selection."""
    if selected:
        with turn.store.read() as db:
            now = turn.clock()
            check_lease(db, run, now)
            rows = [lookup(db, run, now, handle=h) for h in selected]
        for row in rows:
            verified(turn.store.root, row)
    return selected


def issue(db, run, asset):
    handle = identity()
    db.execute(
        "INSERT INTO read_handles VALUES(?,?,?,?,?,NULL)",
        (run["s"], run["id"], run["revision"], handle, asset),
    )
    return handle


def publish(turn, run, ref, ordinal, downloaded, *, derivation=None):
    if (ref == "derived") != bool(derivation):
        raise Rejected("invalid_asset")
    key = (run["s"], run["id"], run["revision"])
    raw, mime, preview = downloaded
    root = turn.store.root
    names = []
    try:
        if mime in MIME.values() and derivation:
            names.append(assets.document(root, raw, mime))
            size, checksum = len(raw), sha256(raw).hexdigest()
        elif mime == "video/mp4":
            names.append(assets.publish_video(root, raw))
            size, checksum = assets.video_info(root, names[0])
        else:
            names.append(assets.original(root, raw, mime))
            size, checksum = len(raw), sha256(raw).hexdigest()
        names.append(names[0] if mime in MIME.values() else assets.render_share(root, preview))
        with turn.store.write() as db:
            now = turn.clock()
            check_lease(db, run, now)
            aid = identity()
            db.execute(
                "INSERT INTO artifacts VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (key[0], aid, *key[1:], ref, ordinal, *names, checksum, mime, size, now + TTL),
            )
            if derivation:
                db.execute(
                    "INSERT INTO rendered_assets(s,asset,kind,spec_digest,preview_sha) VALUES(?,?,?,?,?)",
                    (key[0], aid, *derivation, sha256(preview).hexdigest()),
                )
            return issue(db, run, aid)
    except BaseException:
        for name in names:
            (root / name).unlink(missing_ok=True)
        raise


def verified(root, row):
    try:
        if row["mime"] == "video/mp4":
            if assets.video_info(root, row["original"]) != (row["size"], row["sha"]):
                raise Rejected("media_unavailable")
            return None
        if row["mime"] in MIME.values():
            ext, data = assets.load_document(root, row["original"])
            if MIME[ext] != row["mime"]:
                raise Rejected("media_unavailable")
        else:
            data = assets.load_image(root, row["original"])
    except (OSError, ValueError):
        raise Rejected("media_unavailable") from None
    if len(data) != row["size"] or sha256(data).hexdigest() != row["sha"]:
        raise Rejected("media_unavailable")
    return data


def bind_share(db, run, now, attachments):
    """Bind reviewed automatic-share bytes to this run, never mint a selectable handle."""
    for position, value in enumerate(attachments, 1):
        asset = identity()
        preview = value.asset if value.kind == "image" else ""
        db.execute("INSERT INTO artifacts VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                   (run["s"], asset, run["id"], run["revision"], "automatic", position,
                    value.asset, preview, value.sha, value.mime, value.size, now + TTL))
        yield {"source": "automatic", "mime": value.mime, "original": value.asset,
               "handle": "", "id": asset, "sha": value.sha}
