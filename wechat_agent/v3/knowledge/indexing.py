"""Incremental, disposable topic links. Facts and explicit reply relations live elsewhere."""

from __future__ import annotations

import shutil
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from time import thread_time

from ..context.excerpts import clean
from ..contracts import Rejected, encode
from ..recollection.terms import postings, probes, tokens
from ..scheduling.calendar import DAY
from . import signals

MIN_FREE = 512 << 20
MAX_NEIGHBORS = 48
_WINDOW = 14 * DAY
MAX_TEXT = 2048
BATCH_CHARS = 16384
CPU_SECONDS = 0.025
_STAGES = {"proposal", "change", "statement", "withdrawal"}


def _terms(text):
    return frozenset(t for t in tokens(signals.neutral_terms(text)) if len(t) > 1 and not t.isdigit())


def _specific(shared):
    # A single CJK bigram like 周日 is not a topic. Prefer a common name or a longer term.
    return len(shared) >= 2 or any(
        word.isascii() and (len(word) >= 5 or len(word) >= 3 and any(c.isdigit() for c in word))
        for word in shared
    )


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
        "SELECT e.seq,e.key,e.actor,e.digest,e.at,e.reply_to,substr(e.body,1,?) AS body FROM topic_sources n "
        "JOIN events e ON n.s=e.s AND n.seq=e.seq "
        "WHERE n.s=? AND n.stage='pending' AND NOT e.request AND NOT e.excluded "
        "ORDER BY n.seq LIMIT ?",
        (MAX_TEXT + 1, s, batch),
    ).fetchall()


def _matches(db, s, own):
    """In a busy room a correction may be hundreds of turns away from its proposal."""
    words = sorted(own.terms, key=lambda t: (-len(t), t))[:12]
    match = probes(s, " ".join(words))
    if not match:
        return ()
    return db.execute(
        "SELECT e.seq,e.at,substr(e.body,1,320) FROM events e WHERE e.s=? AND e.reply_to='' "
        "AND e.at BETWEEN ? AND ? AND NOT e.excluded AND NOT e.request AND e.seq IN "
        "(SELECT rowid FROM topic_fts WHERE s=? AND topic_fts MATCH ? AND rowid<? "
        "ORDER BY rowid DESC LIMIT ?)",
        (s, own.at - _WINDOW, own.at + _WINDOW, s, match, own.seq, MAX_NEIGHBORS),
    )


def _prepare(db, s, rows):
    """One bounded read snapshot per batch. Cache only during this call, never across rooms."""

    @lru_cache(maxsize=256)
    def candidate(seq, at, body):
        return Candidate(seq, signals.stage(body), at, _terms(body))

    fts = db.execute("SELECT 1 FROM sqlite_master WHERE name='topic_fts'").fetchone()
    deadline, used = thread_time() + CPU_SECONDS, 0
    updates, earlier = [], []
    for r in rows:
        used += len(r["body"])
        if updates and (used > BATCH_CHARS or thread_time() >= deadline):
            break
        # A partial posting must never hide an exact hit beyond the indexed prefix.
        complete = len(r["body"]) <= MAX_TEXT
        text = clean(r["body"], MAX_TEXT)
        own = candidate(r["seq"], r["at"], text[:320])
        parents = ()
        if not r["reply_to"] and own.stage != "banter" and _specific(own.terms):
            # Look in both time directions. A late arrival may precede a confirmed conclusion.
            adjacent = {n.seq: n for n in earlier if abs(n.at - own.at) <= _WINDOW}
            if fts and own.stage in _STAGES:
                adjacent.update((row[0], candidate(*row)) for row in _matches(db, s, own))
            for sign, order, end in (("<=", "DESC", own.at-_WINDOW), (">", "ASC", own.at+_WINDOW)):
                rows_near = db.execute(
                    "SELECT e.seq,e.at,substr(e.body,1,320) FROM events e "
                    "JOIN topic_sources n ON e.s=n.s AND e.seq=n.seq "
                    f"WHERE e.s=? AND e.seq<? AND e.at {sign} ? AND e.at BETWEEN ? AND ? "
                    "AND NOT e.excluded AND NOT e.request AND e.category!='' AND e.reply_to='' "
                    f"ORDER BY e.at {order},e.seq {order} LIMIT ?",
                    (s, own.seq, own.at, min(own.at, end), max(own.at, end), MAX_NEIGHBORS//2),
                )
                adjacent.update((row[0], candidate(*row)) for row in rows_near)
            parents = _links(own, adjacent.values())
            earlier.append(own)
        terms = postings(s, text) if fts and complete else None
        steps = encode(signals.spans(text)) if complete else "[]"
        updates.append((r, own.stage, parents, steps, terms))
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
        for row, stage, parents, steps, terms in updates:
            seq = row["seq"]
            # Opt-out, exclusion, edits and display of a new request invalidate the exact source.
            if not db.execute(
                "UPDATE topic_sources SET stage=? WHERE s=? AND seq=? AND stage='pending'", (stage, s, seq)
            ).rowcount:
                continue
            db.execute(
                "INSERT OR REPLACE INTO topic_steps VALUES(?,?,?,?,?,?,?)",
                (s, seq, row["key"], row["actor"], row["digest"], steps, int(terms is not None)),
            )
            if terms is not None:
                db.execute("INSERT INTO topic_fts(rowid,s,terms) VALUES(?,?,?)", (seq, s, terms))
            db.executemany(
                "INSERT OR IGNORE INTO topic_links(s,child,parent) "
                "SELECT s,?,seq FROM topic_sources WHERE s=? AND seq=?",
                ((seq, s, p) for p in parents),
            )
    return "batch"


def provisional(db, view, frontier):
    """Bridge a pending correction with already published nodes without waiting for the writer."""
    if not db.execute("SELECT 1 FROM topic_sources WHERE s=? AND stage='pending' AND seq>? AND seq<=? LIMIT 1",
                      (view.s, view.reset, view.through)).fetchone():
        return ()
    # The fallback is bounded and uses precisely the same in-room lexical rule as the worker.
    anchors = {r["seq"]: r for r in frontier if not r["reply_to"]}
    if not anchors:
        return ()
    marks = ",".join("?" for _ in anchors)
    saved = {row[0]: row[1] for row in db.execute(
        f"SELECT seq,stage FROM topic_sources WHERE s=? AND seq IN ({marks})", (view.s, *anchors)
    )}
    if not saved:
        return ()
    def candidate(row):
        return Candidate(row["seq"], signals.stage(row["body"][:320]), row["at"], _terms(row["body"]))

    sources = [candidate(anchors[seq]) for seq in saved]
    words = sorted({t for item in sources for t in item.terms}, key=lambda t: (-len(t), t))[:24]
    if not words:
        return ()
    # Prune *before* limiting the page. A queue of unrelated talk must not hide a pending edit.
    overlap = " OR ".join("instr(lower(substr(body,1,320)),?)" for _ in words)
    predicate = "AND reply_to='' AND seq IN (SELECT seq FROM topic_sources WHERE s=?"
    if "pending" not in saved.values():
        predicate += " AND stage='pending'"
    rows = view.select(db, predicate=predicate + f") AND at BETWEEN ? AND ? AND ({overlap})",
                       params=(view.s, min(r["at"] for r in frontier) - _WINDOW,
                               max(r["at"] for r in frontier) + _WINDOW, *words), limit=MAX_NEIGHBORS)
    neighbors = [candidate(r) for r in rows]
    edges = []
    for own in sources:
        adjacent = [n for n in neighbors if n.seq != own.seq and abs(n.at - own.at) <= _WINDOW]
        edges.extend((own.seq, other, "near_topic") for other in _links(own, adjacent))
    return edges
