"""Rank verified originals. Durable scoped postings prune scans, never supply answer text."""

from __future__ import annotations

import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import dataclass

from ..context.excerpts import clean
from ..knowledge import signals
from ..scheduling.calendar import DAY
from . import semantic
from .terms import probes, tokens

# The next page resumes strictly before the last scanned (event time, sequence) pair.
ROWS = 16384
CHARS = 2_000_000
PAGE = 6


def candidates(texts, terms):
    """Read no URI, query syntax or column name from the model. Exact matches are added separately."""
    if not terms:
        return set()
    try:
        with closing(sqlite3.connect(":memory:")) as index:
            index.execute("PRAGMA temp_store=MEMORY")
            index.execute(
                "CREATE VIRTUAL TABLE postings USING fts5(terms, content='', detail=none, columnsize=0)"
            )
            index.executemany(
                "INSERT INTO postings(rowid,terms) VALUES(?,?)",
                ((i, " ".join(tokens(text))) for i, text in enumerate(texts, 1)),
            )
            match = " OR ".join('"' + item + '"' for item in terms)
            return {
                row[0] - 1
                for row in index.execute("SELECT rowid FROM postings WHERE postings MATCH ?", (match,))
            }
    except sqlite3.OperationalError:
        # Some Python builds omit FTS5. The visibility and scoring rules are identical.
        return {i for i, text in enumerate(texts) if not terms.isdisjoint(tokens(text))}


@dataclass(frozen=True)
class Match:
    seq: int
    focus: str
    quality: float
    date: int
    repeat: str
    at: int
    priority: int


def ranked(rows, query, *, prefiltered=False):
    """Prefer full phrases, then the rare shared terms. Keep distinct dates ahead of echoes."""
    text = query.strip().casefold()
    parts = {k for k in tokens(text) if len(k) >= 2}
    texts = [row[2].casefold() for row in rows]
    ids = set()
    if len(parts) > 1:
        if any(c.isdigit() for c in text):
            # A mixed model identifier can have spaces in the query and none in the message.
            # Never substitute another number just because the product family matched.
            ids = {i for i, value in enumerate(texts) if all(part in value for part in parts)}
        elif prefiltered:
            ids = {i for i, value in enumerate(texts) if not parts.isdisjoint(tokens(value))}
        else:
            ids = candidates(texts, parts)
    literal = {i for i, value in enumerate(texts) if text in value}
    hits = {}
    counts = Counter()
    for idx in ids | literal:
        terms = {p for p in parts if p in texts[idx]}
        hits[idx] = terms
        counts.update(terms)
    ranking = []
    for idx, terms in hits.items():
        if idx not in literal and not terms:
            continue
        focus = text if idx in literal else min(terms, key=lambda t: (counts[t], -len(t), t))
        seq, at, _ = rows[idx]
        weight = sum(1 / counts[t] ** 0.5 for t in sorted(terms))
        score = (1.0 if idx in literal else 0) + weight + len(terms) / max(len(parts), 1)
        # Only break lexical ties. Changes and withdrawals compete with statements by event time.
        priority = signals.priority(texts[idx])
        ranking.append(Match(seq, focus, score, (at + 8 * 3600_000) // DAY, texts[idx], at, priority))
    ranking.sort(
        key=lambda entry: (entry.quality, entry.priority, entry.at, entry.seq),
        reverse=True,
    )
    covered, seen = set(), set()
    days, unique, rest = [], [], []
    for item in ranking:
        if item.repeat in seen:
            rest.append(item)
        elif item.date not in covered or (len(days) < 2 and item.priority > 0):
            days.append(item)
        else:
            unique.append(item)
        seen.add(item.repeat)
        covered.add(item.date)
    return days + unique + rest


def _scope_match(db, view, query):
    # Never use global rank/idf. The clause is nested inside Timeline's permission and date filters.
    match = probes(view.s, query)
    if not match or not db.execute(
        "SELECT 1 FROM topic_steps WHERE s=? AND indexed=1 LIMIT 1", (view.s,)
    ).fetchone():
        return "", ()
    return (
        ("AND (seq IN (SELECT rowid FROM topic_fts WHERE s=? AND topic_fts MATCH ?) "
        "OR NOT EXISTS (SELECT 1 FROM topic_steps p WHERE p.s=events.s AND p.seq=events.seq "
        "AND p.indexed AND p.source_event_id=events.key AND p.actor=events.actor AND p.version=events.digest)) "),
        (view.s, match),
    )


def _scan(db, view, before, predicate="", params=()):
    rows = []
    size = 0
    older = None
    for row in view.select(
        db,
        predicate=predicate + ("AND (at,seq)<(?,?)" if before else ""),
        params=(*params, *(before or ())),
        limit=ROWS + 1,
    ):
        if len(rows) >= ROWS or size >= CHARS:
            older = [rows[-1][1], rows[-1][0]]
            break
        text = clean(row["body"], None)
        rows.append((row["seq"], row["at"], text))
        size += len(text)

    return rows, older


class Retrieval:
    """Keep one bounded ordering of row IDs in this call chain, never a corpus or cross-run cache."""

    def __init__(self, encoder=None):
        self.encoder = encoder
        self._result = None
        self._key = None

    def _rank(self, db, view, query, before):
        key = (view, query.strip().casefold(), before)
        if key == self._key:
            return self._result
        predicate, params = _scope_match(db, view, query)
        try:
            rows, older = _scan(db, view, before, predicate, params)
        except sqlite3.OperationalError:
            if not predicate:
                raise
            # A missing SQLite extension must not hide otherwise accessible originals.
            predicate = ""
            rows, older = _scan(db, view, before)
        lexical = ranked(rows, query, prefiltered=bool(predicate))
        order = [(m.seq, m.focus) for m in lexical]
        leads, state = (), None
        if not any(part == key[1] for _, part in order):
            # FTS negatives can still be semantic neighbors. The optional encoder only
            # scores originals within the same snapshot, never text returned by FTS.
            if predicate and self.encoder is not None:
                rows, _ = _scan(db, view, before)
            leads, state = semantic.related(db, view.s, self.encoder, rows, query)
            # A supplemental candidate is never an exact hit. Preserve the best lexical results.
            if leads:
                known = {seq for seq, _ in order}
                supplement = [(seq, None) for seq in leads if seq not in known]
                order[2:2] = supplement
        self._result = (order, older, state)
        self._key = key
        return self._result

    def page(self, db, view, query, *, before=None, offset=0):
        if not query:
            # Browsing is scoped by a day range or speaker. Page over visible originals only.
            rows = list(view.select(db, limit=PAGE + 1, predicate="AND (at,seq)<(?,?)" if before else "",
                                    params=tuple(before or ())))
            picked = {row["seq"]: "" for row in rows[:PAGE]}
            pending = {"before": [rows[PAGE-1]["at"], rows[PAGE-1]["seq"]]} if len(rows) > PAGE else None
            return picked, pending, None
        order, older, state = self._rank(db, view, query, before)
        picked = dict(order[offset : offset + PAGE])
        pending = None
        if offset + PAGE < len(order):
            pending = {"before": before, "offset": offset + PAGE}
        elif older:
            pending = {"before": older, "offset": 0}
        return picked, pending, state
