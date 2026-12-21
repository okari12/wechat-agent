"""Optional descriptions for exactly one source. Never index the reply or the user's request."""

from __future__ import annotations

from dataclasses import dataclass

from ..persistence.storage import capabilities, policy
from ..policy import features
from ..reporting.reports import clean
from . import image_index


def allowed(db, s, actor):
    return (
        policy(db, s)["kind"] == "group"
        and {"media.read", "history.read"} <= capabilities(db, s, actor)
        and all(features.allowed(db, s, k) for k in ("archive", "image_history", "vision"))
        and db.execute("SELECT 1 FROM media_policy WHERE s=? AND enabled AND indexing!='off'", (s,)).fetchone()
        is not None
    )


def eligible(db, run, row):
    return (
        allowed(db, run["s"], run["actor"])
        and db.execute(
            "SELECT 1 FROM media m JOIN events e ON e.s=m.s AND e.key=m.event "
            "JOIN media_vectors v ON v.s=m.s AND v.sha=m.sha AND v.version=? "
            "WHERE m.s=? AND m.event=? AND m.ordinal=? AND m.sha=? AND m.state='ready' AND NOT e.excluded",
            (image_index.VECTOR, run["s"], row["event"], row["ordinal"], row["sha"]),
        ).fetchone()
        is not None
    )


@dataclass(frozen=True)
class Observation:
    event: str
    ordinal: int
    sha: str
    caption: str

    @classmethod
    def make(cls, row, text):
        if not isinstance(text, str) or not 1 <= len(text) <= 160 or clean(text, 160) != text or "[已隐藏]" in text:
            return None
        return cls(row["event"], row["ordinal"], row["sha"], text)

    def save(self, db, run, now):
        if (
            run["revision"] != 1
            or not eligible(db, run, vars(self))
            or db.execute("SELECT 1 FROM fragments WHERE s=? AND run=?", (run["s"], run["id"])).fetchone()
        ):
            return
        db.execute(
            "INSERT OR IGNORE INTO image_notes VALUES(?,?,?,?,?,?,?)",
            (run["s"], self.event, self.ordinal, self.sha, run["event"], self.caption, now),
        )


def find(db, run, view, keyword):
    """Apply the same time, scope, reference and member filters before selecting five hits."""
    rows = db.execute(
        "WITH visible AS (SELECT s,key,at,seq,author,kind,body FROM events WHERE " + view.where + "),"
        " notes AS (SELECT n.s,n.event,n.caption FROM image_notes n "
        "JOIN media m ON m.s=n.s AND m.event=n.event AND m.ordinal=n.ordinal AND m.sha=n.sha "
        "JOIN events r ON r.s=n.s AND r.key=n.request WHERE n.s=? AND n.ordinal=1 AND n.created<=? "
        "AND r.seq<=? AND NOT r.excluded AND m.state='ready') "
        "SELECT e.at,e.author,e.body,n.caption,count(*) OVER () AS hits FROM visible e "
        "LEFT JOIN notes n ON n.s=e.s AND n.event=e.key AND e.kind='image' "
        "WHERE instr(lower(e.body),lower(?))>0 OR instr(lower(n.caption),lower(?))>0 "
        "ORDER BY e.at DESC,e.seq DESC LIMIT 5",
        (*view.params, run["s"], run["anchor"], run["through_seq"], keyword, keyword),
    ).fetchall()
    items = [
        dict(r, body=r["caption"], source_label="历史图片描述（未重新查看原图） ") if r["caption"] else r for r in rows
    ]
    return (rows[0]["hits"] if rows else 0), items
