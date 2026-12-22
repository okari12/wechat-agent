"""Local, expiring references for material. No tool receives a host file path."""

from __future__ import annotations

from hashlib import sha256

from ..contracts import Rejected, identity
from ..documents.formats import MIME
from ..persistence.runtime import check_lease
from ..persistence.storage import valid
from . import assets

TTL = 15 * 60_000


def previous_images(db, run, ref, now):
    """Keep direct parts in the same original order as a merged card."""
    return db.execute(
        "WITH last AS (SELECT o.s,o.run,r.event FROM runs r JOIN outbox o ON o.s=r.s AND o.run=r.id "
        "WHERE r.s=? AND r.actor=? AND r.state='committed' AND r.through_seq<? "
        "AND (o.kind IN ('image','forward_bundle') OR EXISTS "
        "(SELECT 1 FROM presentations p WHERE p.s=o.s AND p.item=o.id)) AND (?='' OR o.id=? OR r.event=?) "
        "ORDER BY r.through_seq DESC,o.part DESC LIMIT 1), originals AS ("
        "SELECT p.asset,o.s,o.id,o.state,o.kind,a.expires,row_number() OVER (ORDER BY o.part,p.position) AS ordinal "
        "FROM last l JOIN outbox o ON o.s=l.s AND o.run=l.run "
        "JOIN presentations p ON p.s=o.s AND p.item=o.id JOIN artifacts a ON a.s=p.s AND a.id=p.asset "
        "WHERE (? IN ('',o.id,l.event)) AND a.source NOT IN ('derived','automatic') AND a.mime LIKE 'image/%') "
        "SELECT asset,ordinal FROM originals o WHERE kind!='text' AND state='confirmed' AND expires>? "
        "AND NOT EXISTS (SELECT 1 FROM assistant_parts m WHERE m.s=o.s AND m.item=o.id AND m.withdrawn) "
        "ORDER BY ordinal",
        (run["s"], run["actor"], run["through_seq"], ref, ref, ref, ref, now))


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


def publish(turn, run, ref, ordinal, downloaded, *, derivation=None, settle=None):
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
            if settle:
                settle(db, size)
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
