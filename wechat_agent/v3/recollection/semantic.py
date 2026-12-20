"""Rank only already-visible occurrences. A semantic neighbor is a search lead, not a match."""

from __future__ import annotations

import math
import sqlite3
from time import monotonic

from . import reranker
from .indexing import config


def _vectors(db, s, encoder, visible):
    # SQLite host-parameter limits vary. No vector from another member outside a narrowed
    # timeline may influence either the similarity score or the acceptance threshold.
    for start in range(0, len(visible), 400):
        block = visible[start : start + 400]
        for seq, vector in db.execute(
            "SELECT v.seq,v.vector FROM text_vectors v JOIN events e ON e.seq=v.seq AND e.s=v.s "
            "WHERE v.s=? AND v.version=? AND e.digest=v.source_digest AND NOT e.excluded "
            "AND NOT e.request AND v.seq IN (" + ",".join("?" for _ in block) + ")",
            (s, encoder.version, *block),
        ):
            if isinstance(vector, bytes) and len(vector) == encoder.dimension:
                yield seq, vector


def _distinct(scores, rows, limit):
    # Require a meaningful separation for weaker neighbors. Never let repeated copies vote.
    ordered = sorted(scores, key=lambda pair: pair[1], reverse=True)
    unique = {}
    for seq, score in ordered:
        if not math.isfinite(score) or not -1.001 <= score <= 1.001:
            raise ValueError("invalid_scores")
        if len(unique) >= limit:
            break
        unique.setdefault(rows[seq], (seq, score))
    return list(unique.values())


def _choose(scores, rows, *, scorer=None, query="", deadline=0):
    best = _distinct(scores, rows, reranker.TOP_K if scorer is not None else 3)
    baseline = _coarse(best)
    if scorer is not None:
        selected = reranker.refine(scorer, query, best, rows, deadline=deadline, baseline=baseline)
        if selected is not None:
            return selected
    return baseline


def _coarse(best):
    if not best:
        return ()
    top = best[0][1]
    gap = top - best[1][1] if len(best) > 1 else None
    # Dense neighborhoods of generic, near-duplicate messages produce high raw similarities.
    # With no meaningful separation, require stronger absolute evidence.
    if top < 0.60 and (gap is None or gap < 0.02 or top < 0.45 or (top < 0.50 and gap < 0.08)):
        return ()
    return tuple(seq for seq, score in best[:2] if score >= max(0.48, top - 0.025) or score == top)


def related(db, s, encoder, rows, query):
    if not rows or len(query) < 3 or any(x.isdigit() for x in query):
        return (), None
    cfg = config(db, s)
    if not cfg:
        return (), None
    if encoder is None:
        return (), "unavailable"
    start = monotonic()
    try:
        source = {seq: body for seq, _, body in rows if body and body != "[已隐藏]"}
        vectors = dict(_vectors(db, s, encoder, list(source)))
        if not vectors:
            return (), "unindexed"
        if monotonic() - start > 0.75:
            return (), "busy"
        values = encoder.scores(query, list(vectors.values()))
        if len(values) != len(vectors):
            raise ValueError("invalid_scores")
        if monotonic() - start > 1.25:
            return (), "busy"
        selected = _choose(
            list(zip(vectors, values, strict=True)),
            source,
            scorer=getattr(encoder, "reranker", None),
            query=query,
            deadline=start + 1.25,
        )
        return selected, "ready" if len(vectors) == len(source) else "partial"
    except (sqlite3.Error, ValueError, ImportError, ArithmeticError, RuntimeError, OSError):
        return (), "unavailable"
