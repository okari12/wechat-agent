"""Local-only visual candidates. An occurrence keeps its own author, source and time."""
from __future__ import annotations

from heapq import nsmallest
import shutil

from .contracts import Rejected, identifier
from .storage import capabilities, policy

VECTOR = "rgb-8x8-v1"
MIN_FREE = 512 << 20
# Conservative colour-layout filter. An exact digest always ranks ahead of a visual hit.
MAX_SQUARED = 22**2 * 8 * 8 * 3

_OCCURRENCES = (
    " FROM media m JOIN events e ON e.s=m.s AND e.key=m.event "
    "LEFT JOIN media_files f ON f.s=m.s AND f.sha=m.sha "
    "LEFT JOIN media_vectors v ON v.s=m.s AND v.sha=m.sha AND v.version=? "
    "LEFT JOIN media_gaps g ON g.s=m.s AND g.sha=m.sha AND g.version=? "
    "WHERE m.s=? AND NOT e.excluded "
)


def _config(db, s):
    policy(db, s)
    return db.execute("SELECT * FROM media_policy WHERE s=? AND enabled", (s,)).fetchone()


def status(db, s, now):
    cfg = _config(db, s)
    stats = db.execute(
        "SELECT COUNT(*) FILTER (WHERE m.state='ready' AND g.sha IS NULL) AS ready,"
        "COUNT(DISTINCT m.sha) FILTER (WHERE m.state='ready' AND g.sha IS NULL) AS 'distinct',"
        "COUNT(DISTINCT v.sha) AS indexed,"
        "COUNT(*) FILTER (WHERE m.state='pending' AND m.expires>?) AS pending,"
        "COUNT(*) FILTER (WHERE m.state IN ('unavailable','disabled') OR g.sha IS NOT NULL "
        "OR (m.state='pending' AND m.expires<=?)) AS missing" + _OCCURRENCES,
        (now, now, VECTOR, VECTOR, s),
    ).fetchone()
    return dict(stats, enabled=bool(cfg), indexing=cfg["indexing"] if cfg else "off")


def _visible(db, s, sha):
    return db.execute(
        "SELECT 1 FROM media m JOIN events e ON e.s=m.s AND e.key=m.event "
        "WHERE m.s=? AND m.sha=? AND m.state='ready' AND NOT e.excluded LIMIT 1", (s, sha),
    ).fetchone() is not None


def exclude(db, s, event):
    for (sha,) in db.execute("SELECT DISTINCT sha FROM media WHERE s=? AND event=? AND sha!=''", (s, event)):
        if not _visible(db, s, sha):
            db.execute("DELETE FROM media_vectors WHERE s=? AND sha=?", (s, sha))
            db.execute("DELETE FROM media_gaps WHERE s=? AND sha=?", (s, sha))


def reindex(library, s, batch, load, inspect):
    """Resume by anti-join, recording unreadable files separately so a gap never blocks the queue."""
    if type(batch) is not int or not 1 <= batch <= 32:
        raise Rejected("invalid_batch")
    with library.store.read() as db:
        cfg = _config(db, s)
        if not cfg or cfg["indexing"] != "all":
            return {"state": "disabled", "processed": 0}
        todo = db.execute(
            "SELECT DISTINCT m.sha" + _OCCURRENCES +
            "AND m.state='ready' AND v.sha IS NULL AND g.sha IS NULL LIMIT ?", (VECTOR, VECTOR, s, batch),
        ).fetchall()
    count = 0
    for (sha,) in todo:
        if shutil.disk_usage(library.store.root).free < MIN_FREE:
            return {"state": "low_space", "processed": count}
        try:
            _, vector = inspect(load(library.store.root, s, sha), vector=True)
        except Rejected:
            vector = None
        if shutil.disk_usage(library.store.root).free < MIN_FREE:
            return {"state": "low_space", "processed": count}
        with library.store.write(background=True) as db:
            if db is None:
                return {"state": "busy", "processed": count}
            current = _config(db, s)
            if not current or current["indexing"] != "all" or current["generation"] != cfg["generation"]:
                return {"state": "disabled", "processed": count}
            if not _visible(db, s, sha):
                continue
            if vector:
                db.execute("INSERT OR IGNORE INTO media_vectors VALUES(?,?,?,?)", (s, sha, VECTOR, vector))
            else:
                db.execute("INSERT OR IGNORE INTO media_gaps SELECT ?,?,? WHERE NOT EXISTS "
                           "(SELECT 1 FROM media_vectors WHERE s=? AND sha=? AND version=?)",
                           (s, sha, VECTOR, s, sha, VECTOR))
            count += 1
    return {"state": "batch" if todo else "idle", "processed": count}


def candidates(db, s, actor, event, ordinal, *, limit=5, through=None):
    grants = capabilities(db, s, identifier(actor))
    if "media.read" not in grants or not _config(db, s):
        raise Rejected("media_forbidden")
    if (type(limit) is not int or not 1 <= limit <= 20 or type(ordinal) is not int or not 1 <= ordinal <= 24):
        raise Rejected("invalid_arguments")
    visible = _OCCURRENCES + "AND m.state='ready' AND f.sha IS NOT NULL AND e.seq<=? AND (e.actor=? OR ?) "
    bound = (VECTOR, VECTOR, s, through if through is not None else 2**63-1, actor, int("history.read" in grants))
    ref = db.execute("SELECT m.sha,f.size,v.descriptor" + visible + "AND m.event=? AND m.ordinal=?",
                     (*bound, identifier(event), ordinal)).fetchone()
    if not ref:
        raise Rejected("image_not_found")
    rows = db.execute(
        "SELECT e.seq,e.at,m.event,m.ordinal,m.sha,f.size,v.descriptor" + visible +
        "AND NOT (m.event=? AND m.ordinal=?) AND (m.sha=? OR (? AND v.sha IS NOT NULL))",
        (*bound, event, ordinal, ref["sha"], int(ref["descriptor"] is not None)),
    )

    def ranked():
        for row in rows:
            exact = ref["sha"] == row["sha"]
            distance = 0 if exact else sum((a-b)**2 for a, b in zip(ref["descriptor"], row["descriptor"], strict=True))
            if distance <= MAX_SQUARED:
                yield ((not exact, distance, -row["at"], -row["seq"], row["ordinal"]),
                       {"sha": row["sha"], "size": row["size"], "event": row["event"],
                        "ordinal": row["ordinal"], "at": row["at"],
                        "match": "exact" if exact else "visual"})

    return ref, [hit for _, hit in nsmallest(limit, ranked(), key=lambda pair: pair[0])]
