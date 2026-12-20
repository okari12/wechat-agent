"""A bounded, disposable FTS5 view. Only redacted tokens from this timeline enter the index."""

from __future__ import annotations

import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import dataclass

from ..calendar import DAY
from ..excerpts import clean
from ..knowledge import signals
from . import semantic
from .terms import tokens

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


def ranked(rows, query):
    """Prefer full phrases, then the rare shared terms. Keep distinct dates ahead of echoes."""
    text = query.strip().casefold()
    parts = {k for k in tokens(text) if len(k) >= 2}
    texts = [row[2].casefold() for row in rows]
    ids = candidates(texts, parts) if len(parts) > 1 and not any(c.isdigit() for c in text) else set()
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


def _scan(db, view, before):
    rows = []
    size = 0
    older = None
    for row in view.select(
        db,
        predicate="AND (at,seq)<(?,?)" if before else "",
        params=tuple(before or ()),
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
        rows, older = _scan(db, view, before)
        lexical = ranked(rows, query)
        order = [(m.seq, m.focus) for m in lexical]
        leads, state = (), None
        if not any(part == key[1] for _, part in order):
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
        order, older, state = self._rank(db, view, query, before)
        picked = dict(order[offset : offset + PAGE])
        pending = None
        if offset + PAGE < len(order):
            pending = {"before": before, "offset": offset + PAGE}
        elif older:
            pending = {"before": older, "offset": 0}
        return picked, pending, state
