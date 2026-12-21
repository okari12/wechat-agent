"""Host-only local text projection. Batch computation never holds the writer or a WAL snapshot."""

from __future__ import annotations

import logging
import shutil
import sqlite3

from ..context.excerpts import clean
from ..contracts import Rejected, identity
from ..knowledge import indexing as topics
from ..knowledge.schema import PUBLISHED
from ..persistence.storage import policy
from ..policy import features

MIN_FREE = 512 << 20
_LOG = logging.getLogger(__name__)
_WHERE = "NOT e.excluded AND NOT e.request AND e.category='text' AND e.kind='text' " + PUBLISHED.format(e="e")


def configure(db, s, *, mode, available):
    if policy(db, s)["kind"] != "group" or mode not in ("all", "new", "off"):
        raise Rejected("invalid_arguments")
    if mode != "off":
        features.require(db, s, "archive")
        if not available:
            raise Rejected("service_unavailable")
    row = db.execute("SELECT mode FROM text_index_policy WHERE s=?", (s,)).fetchone()
    if mode == (row[0] if row else "off"):
        return
    cutoff = (
        db.execute("SELECT coalesce(max(seq),0) FROM events WHERE s=?", (s,)).fetchone()[0]
        if mode == "new"
        else 0
    )
    db.execute(
        "INSERT INTO text_index_policy VALUES(?,?,?,?,'',?) ON CONFLICT(s) DO UPDATE SET "
        "mode=excluded.mode,generation=excluded.generation,since_seq=excluded.since_seq,"
        "version='',through_seq=excluded.through_seq",
        (s, mode, identity(), cutoff, cutoff),
    )
    db.execute("UPDATE scopes SET policy=policy+1 WHERE s=?", (s,))


def config(db, s):
    return db.execute(
        "SELECT p.* FROM text_index_policy p JOIN scopes c ON p.s=c.s "
        "WHERE p.s=? AND c.enabled AND c.kind='group' AND p.mode!='off' "
        "AND NOT EXISTS (SELECT 1 FROM features WHERE s=p.s AND name='archive' AND NOT enabled)",
        (s,),
    ).fetchone()


def _pending(db, cfg, version, batch):
    through = cfg["through_seq"] if cfg["version"] == version else cfg["since_seq"]
    return db.execute(
        "SELECT seq,digest,body FROM events e WHERE e.s=? AND e.seq>? AND "
        + _WHERE
        + "AND (?='all' OR e.origin='live') ORDER BY seq LIMIT ?",
        (cfg["s"], through, cfg["mode"], batch),
    ).fetchall()


def _compute(encoder, rows):
    texts = [clean(row["body"], None) for row in rows]
    passages = list(dict.fromkeys(text for text in texts if text and text != "[已隐藏]"))
    if not passages:
        return []
    values = encoder.encode(passages)
    if len(values) != len(passages) or any(
        not isinstance(v, bytes) or len(v) != encoder.dimension for v in values
    ):
        raise ValueError("invalid_vectors")
    material = dict(zip(passages, values))
    return [(row, material[t]) for row, t in zip(rows, texts) if t in material]


def advance(store, s, encoder, *, batch=24):
    if encoder is None:
        return "unavailable"
    if type(batch) is not int or not 1 <= batch <= 32:
        raise Rejected("invalid_arguments")
    with store.read() as db:
        cfg = config(db, s)
        if not cfg:
            return "off"
        rows = _pending(db, cfg, encoder.version, batch)
    if not rows:
        return "idle"
    if shutil.disk_usage(store.root).free < MIN_FREE:
        return "low_space"
    vectors = _compute(encoder, rows)
    with store.write(background=True) as db:
        if db is None:
            return "busy"
        current = config(db, s)
        if not current or tuple(current) != tuple(cfg):
            return "changed"
        for row, vector in vectors:
            db.execute(
                "INSERT OR REPLACE INTO text_vectors(s,seq,version,source_digest,vector) "
                "SELECT e.s,e.seq,?,e.digest,? FROM events e WHERE e.s=? AND e.seq=? AND e.digest=? AND "
                + _WHERE,
                (encoder.version, vector, s, row["seq"], row["digest"]),
            )
        db.execute(
            "UPDATE text_index_policy SET through_seq=?,version=? WHERE s=?",
            (rows[-1]["seq"], encoder.version, s),
        )
    return "batch"


def _targets(db, scope, archive, previous):
    if scope:
        return [scope.key]
    if not archive:
        return [row[0] for row in db.execute("SELECT s FROM text_index_policy WHERE mode!='off'")]
    # One topic batch per tick across the whole host. Wrap without loading all active rooms.
    sql = "SELECT s FROM topic_sources WHERE stage='pending' AND s>? ORDER BY s LIMIT 1"
    row = db.execute(sql, (previous,)).fetchone() or db.execute(sql, ("",)).fetchone()
    return [row[0]] if row else []


def worker(app, scope, stop, *, archive=False):
    """The archive shares neither the vector worker nor a foreground model slot."""
    warned = False
    previous = ""
    while not stop.is_set():
        delay = 3 if archive else 30
        try:
            with app.store.read() as db:
                targets = _targets(db, scope, archive, previous)
            for s in targets:
                if stop.is_set():
                    return
                previous = s
                status = topics.advance(app.store, s) if archive else advance(app.store, s, app.history_encoder)
                if status == "low_space":
                    if not warned:
                        _LOG.warning("v3_text_index_low_space")
                    warned = True
                    delay = 60
                    break
                warned = False
                if status == "batch":
                    delay = 0.25
                elif status == "busy":
                    delay = 1
                    break
        except (OSError, sqlite3.Error, Rejected, RuntimeError, ValueError, ImportError):
            delay = 30
            _LOG.warning("v3_text_index_paused")
        stop.wait(delay)
