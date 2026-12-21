"""Resolve public identities inside one visible timeline. Internal actor IDs never enter replies."""

from __future__ import annotations

import unicodedata

from ..context.excerpts import clean
from ..contracts import Rejected
from ..policy import features
from .schema import PUBLISHED

_VISIBLE = PUBLISHED.format(e="e")


def active(db, s):
    return features.allowed(db, s, "grounded_memory") and features.allowed(db, s, "memory")


def lookup(name):
    return unicodedata.normalize("NFKC", name).casefold().strip()


def clean_name(value, actor):
    name = clean(value, 36)
    if not name or "[已隐藏]" in name or lookup(name) == lookup(actor) or len(value) > 36:
        return ""
    return name


def anchor(db, s, actor):
    db.execute("INSERT OR IGNORE INTO memory_identities(s,wxid) VALUES(?,?)", (s, actor))


def assign(db, s, actor, kind, value, key, seq):
    current = db.execute(
        "SELECT a.name,a.valid_from,e.at,e.excluded FROM memory_aliases a "
        "JOIN events e ON e.s=a.s AND e.key=a.source_event_id WHERE a.s=? AND a.wxid=? "
        "AND a.kind=? AND a.valid_to IS NULL ORDER BY a.valid_from DESC LIMIT 1",
        (s, actor, kind),
    ).fetchone()
    if current:
        if current["valid_from"] >= seq:
            raise Rejected("stale_fact")
        if kind != "confirmed":
            when = db.execute("SELECT at FROM events WHERE s=? AND key=?", (s, key)).fetchone()[0]
            if when < current["at"] or (current["name"] == value and not current["excluded"]):
                return
        db.execute(
            "UPDATE memory_aliases SET valid_to=? WHERE s=? AND wxid=? AND kind=? AND valid_to IS NULL",
            (seq, s, actor, kind),
        )
    if value:
        anchor(db, s, actor)
        db.execute(
            "INSERT INTO memory_aliases(s,wxid,kind,name,lookup,valid_from,source_event_id) "
            "VALUES(?,?,?,?,?,?,?)",
            (s, actor, kind, value, lookup(value), seq, key),
        )


def observe(db, s, message, seq):
    if not (message.group_card or message.nickname) or not active(db, s):
        return
    for kind, raw in (("card", message.group_card), ("nickname", message.nickname)):
        assign(db, s, message.actor, kind, clean_name(raw, message.actor), message.key, seq)


def identities(db, view, speaker):
    if not active(db, view.s):
        return set()
    return {
        r[0]
        for r in db.execute(
            "SELECT DISTINCT a.wxid FROM memory_aliases a JOIN events e ON a.s=e.s AND a.source_event_id=e.key "
            "AND e.actor=a.wxid WHERE a.s=? AND a.lookup=? AND e.seq>? AND e.seq<=? AND e.at<=? "
            "AND NOT e.excluded AND a.valid_from<=? AND (a.kind!='confirmed' OR a.valid_to IS NULL) "
            "AND NOT EXISTS (SELECT 1 FROM events boundary WHERE boundary.s=a.s AND boundary.seq=a.valid_to "
            "AND boundary.seq<=? AND boundary.at<=?) "
            + _VISIBLE + "AND (?='' OR a.wxid=?) LIMIT 2",
            (
                view.s,
                lookup(speaker),
                view.reset,
                view.through,
                view.end,
                view.through,
                view.through,
                view.start,
                view.only,
                view.only,
            ),
        )
    }


def public_name(db, view, actor, *, personal=False):
    if not active(db, view.s):
        return ""
    for row in db.execute(
        "SELECT a.name FROM memory_aliases a JOIN events e ON e.s=a.s AND e.key=a.source_event_id "
        "AND e.actor=a.wxid WHERE a.s=? AND a.wxid=? AND e.seq>? AND e.seq<=? AND e.at<=? AND NOT e.excluded "
        + _VISIBLE + "AND (? OR a.kind='card') AND (a.valid_to IS NULL OR a.valid_to>?) ORDER BY CASE a.kind WHEN 'card' THEN 0 "
        "WHEN 'confirmed' THEN 1 ELSE 2 END,a.valid_from DESC LIMIT 3",
        (view.s, actor, view.reset, view.through, view.end, personal, view.through),
    ):
        if name := clean_name(row["name"], actor):
            return name
    return ""


def requested(db, view, actor, name, text, reference):
    """A verified spelling in the request or the unique quoted publisher binds a person filter."""
    normalized = lookup(text)
    if lookup(name) in normalized:
        return True
    if (
        reference
        and view.select(db, predicate="AND key=? AND actor=?", params=(reference, actor), limit=1).fetchone()
    ):
        return True
    hints = db.execute(
        "SELECT DISTINCT a.name FROM memory_aliases a JOIN events e ON e.s=a.s AND e.key=a.source_event_id "
        "AND e.actor=a.wxid WHERE a.s=? AND a.wxid=? AND e.seq>? AND e.seq<=? AND e.at<=? AND NOT e.excluded "
        + _VISIBLE + "AND instr(?,a.lookup)>0 AND length(a.lookup)>=2 ORDER BY length(a.lookup) DESC LIMIT 8",
        (view.s, actor, view.reset, view.through, view.end, normalized),
    )
    for row in hints:
        if view._identities(db, row["name"]) == {actor}:
            return True
    return False
