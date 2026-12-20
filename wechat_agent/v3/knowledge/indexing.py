"""Incremental, disposable topic links. Facts and explicit reply relations live elsewhere."""

from __future__ import annotations

import shutil
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache

from ..calendar import DAY
from ..contracts import Rejected
from ..recollection.terms import tokens
from . import signals

MIN_FREE = 512 << 20
MAX_NEIGHBORS = 48
_WINDOW = 2 * DAY
_STAGES = {"proposal", "change", "statement", "withdrawal"}


def _terms(text):
    return frozenset(t for t in tokens(signals.neutral_terms(text)) if len(t) > 1 and not t.isdigit())


def _specific(shared):
    # A single CJK bigram like 周日 is not a topic. Prefer a common name or a longer term.
    return len(shared) >= 2 or any(word.isascii() and len(word) >= 5 for word in shared)


@dataclass(frozen=True)
class Candidate:
    seq: int
    stage: str
    at: int
    terms: frozenset


def _links(source, neighbors):
    if source.stage == "banter" or not _specific(source.terms):
        return ()
    counts = Counter(term for item in neighbors for term in item.terms)
    scores = []
    for item in neighbors:
        if item.stage == "banter" or not ({source.stage, item.stage} & _STAGES):
            continue
        common = source.terms & item.terms
        if not _specific(common):
            continue
        # No name, speaker, embedding or popularity score can join two unrelated conversations.
        similarity = len(common) / min(len(source.terms), len(item.terms))
        if similarity < 0.22:
            continue
        weight = sum(1 / (1 + counts[t]) for t in common)
        scores.append((weight, similarity, -abs(source.at - item.at), item.seq))
    return tuple(item[-1] for item in sorted(scores, reverse=True)[:2])


def _pending(db, s, batch):
    return db.execute(
        "SELECT e.seq,e.at,substr(e.body,1,320) AS body,e.reply_to FROM topic_sources n "
        "JOIN events e ON n.s=e.s AND n.seq=e.seq "
        "WHERE n.s=? AND n.stage='pending' AND NOT e.request AND NOT e.excluded "
        "ORDER BY n.seq LIMIT ?",
        (s, batch),
    ).fetchall()


def _prepare(db, s, rows):
    """One bounded read snapshot per batch. Cache only during this call, never across rooms."""

    @lru_cache(maxsize=256)
    def candidate(seq, at, body):
        return Candidate(seq, signals.stage(body), at, _terms(body))

    updates = []
    for r in rows:
        own = candidate(r["seq"], r["at"], r["body"])
        parents = ()
        if not r["reply_to"] and own.stage != "banter" and _specific(own.terms):
            adjacent = db.execute(
                "SELECT e.seq,e.at,substr(e.body,1,320) FROM events e "
                "JOIN topic_sources n ON e.s=n.s AND e.seq=n.seq "
                "WHERE e.s=? AND e.seq<? AND e.at BETWEEN ? AND ? AND NOT e.excluded AND NOT e.request "
                "AND e.category='text' AND e.kind='text' AND e.reply_to='' "
                "ORDER BY e.at DESC,e.seq DESC LIMIT ?",
                (s, own.seq, own.at - _WINDOW, own.at + _WINDOW, MAX_NEIGHBORS),
            )
            parents = _links(own, [candidate(*row) for row in adjacent])
        updates.append((own.seq, own.stage, parents))
    return updates


def advance(store, s, *, batch=24):
    if type(batch) is not int or not 1 <= batch <= 64:
        raise Rejected("invalid_arguments")
    with store.read() as db:
        pending = _pending(db, s, batch)
        if not pending:
            return "idle"
        if shutil.disk_usage(store.root).free < MIN_FREE:
            return "low_space"
        updates = _prepare(db, s, pending)
    with store.write(background=True) as db:
        if db is None:
            return "busy"
        for seq, stage, parents in updates:
            # Opt-out, exclusion, edits and display of a new request invalidate the exact source.
            if not db.execute(
                "UPDATE topic_sources SET stage=? WHERE s=? AND seq=? AND stage='pending'", (stage, s, seq)
            ).rowcount:
                continue
            db.executemany(
                "INSERT OR IGNORE INTO topic_links(s,child,parent) "
                "SELECT s,?,seq FROM topic_sources WHERE s=? AND seq=?",
                ((seq, s, p) for p in parents),
            )
    return "batch"
