"""Projected history fields and scope-bound evidence lookups."""
from __future__ import annotations

from .excerpts import excerpt


def classify(kind: str, body: str) -> tuple[str, int]:
    value = body.strip()
    if kind in ("bot", "system") or not value or value.startswith("/"):
        return "", 0
    if kind == "sticker" or value in ("[表情包]", "[动画表情]", "[表情]"):
        return "stickers", 0
    if kind in ("image", "voice", "video", "file") or value in ("[图片]", "[语音]", "[视频]"):
        return "media", 0
    if kind == "card" or "https://" in value.lower() or "http://" in value.lower():
        return "shares", 0
    return "text", len(value)


def timeline(db, s, start, end, through):
    return db.execute(
        "SELECT seq,actor,at,category,characters FROM events "
        "WHERE s=? AND at>=? AND at<? AND seq<=? AND NOT request AND NOT excluded AND category!='' "
        "ORDER BY at,seq", (s, start, end, through),
    )


def recent(db, s, end, through, count):
    rows = db.execute(
        "SELECT seq,actor,at,category,characters FROM events "
        "WHERE s=? AND at<? AND seq<=? AND NOT request AND NOT excluded AND category!='' "
        "ORDER BY at DESC,seq DESC LIMIT ?", (s, end, through, count),
    ).fetchall()
    return rows[::-1]


def relations(db, s, start, end, through):
    """Return references only. The sampler intersects both endpoints with its own eligible rows."""
    bounds = (s, start, end, through)
    return db.execute(
        "SELECT p.seq,c.seq,'reply' FROM events c JOIN events p ON p.s=c.s AND p.key=c.reply_to "
        "WHERE c.s=? AND c.reply_to!='' AND c.at>=? AND c.at<? AND c.seq<=? "
        "UNION ALL SELECT p.seq,c.seq,r.relation FROM evidence_edges r "
        "JOIN events p ON p.s=r.s AND p.key=r.parent JOIN events c ON c.s=r.s AND c.key=r.child "
        "WHERE r.s=? AND c.at>=? AND c.at<? AND c.seq<=?", (*bounds, *bounds),
    )


def selected(db, s, ids):
    """Stream only selected rows. Keep at most one full source in memory at a time."""
    if not ids:
        return
    placeholders = ",".join("?" for _ in ids)
    limit = min(512, max(96, 19_000 // len(ids)))
    for key, actor, body, at, author, kind in db.execute(
        "SELECT key,actor,body,at,author,kind FROM events "
        f"WHERE s=? AND seq IN ({placeholders}) AND NOT excluded AND NOT request ORDER BY at,seq",
        (s, *ids),
    ):
        if len(body) > limit:
            # Redaction can reduce an entire link to a short string. It is never a verbatim quote.
            body, kind = excerpt(body, limit), "excerpt"
        yield key, actor, body, at, author, kind


LIVE_MS = 300_000


def activity(db, s, start, end, through, *, count=False):
    """The threshold and its report must measure precisely the same live events."""
    fields = "count(*)" if count else "e.seq,e.actor,e.at,e.category,e.characters"
    suffix = "" if count else " ORDER BY e.at,e.seq"
    return db.execute(
        f"SELECT {fields} FROM events e JOIN scopes c ON c.s=e.s WHERE e.s=? AND e.at>=? AND e.at<? "
        "AND e.seq<=? AND e.origin='live' AND NOT e.request AND NOT e.excluded AND e.category!='' "
        "AND e.actor!=c.account AND e.at<=e.received AND e.received-e.at<?" + suffix,
        (s, start, end, through, LIVE_MS),
    )
