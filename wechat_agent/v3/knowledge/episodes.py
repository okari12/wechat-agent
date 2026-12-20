"""Construct an attributable topic card from the permitted source rows at read time."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import chain

from . import aliases, signals

GUIDE = (
    "topics 按发言时间列出同话题线索，stage 只描述说法，statement 只代表有人这样说。"
    "near_topic 表示词语相近，不等于引用或定案。核对原话、对象、否定、更正和后续撤销。"
    "context_warning 表示有玩笑、复读或本人否认，不能当真。带缺口的链不能推出结论。"
    "只有来源、人物、时序吻合的明确确认才可说明最后决定。"
)
_MAX_EDGES = 36


def response_window(db, view, row):
    """Visible next eight messages can lower confidence but cannot certify a proposition."""
    own = " AND actor=?" if view.only else ""
    values = (
        view.s,
        view.reset,
        view.through,
        row["at"],
        row["seq"],
        min(view.end, row["at"] + 180_000),
    )
    return db.execute(
        "SELECT seq,actor,reply_to,kind,substr(body,1,256) AS body FROM events "
        "WHERE s=? AND seq>? AND seq<=? AND (at,seq)>(?,?) AND at<=? AND NOT request AND NOT excluded "
        "AND (kind='sticker' OR (kind='text' AND category='text'))" + own + " ORDER BY at,seq LIMIT 8",
        (*values, view.only) if view.only else values,
    )


def _links(db, view, frontier, *, include_similar):
    by_key = {r["key"]: r["seq"] for r in frontier}
    marks = ",".join("?" for _ in by_key)
    tagged = db.execute(
        "SELECT p.seq,c.seq,l.relation FROM evidence_edges l JOIN events p ON p.s=l.s AND p.key=l.parent "
        "JOIN events c ON c.s=l.s AND c.key=l.child WHERE l.s=? AND "
        f"(l.parent IN ({marks}) OR l.child IN ({marks})) ORDER BY c.seq DESC LIMIT ?",
        (view.s, *by_key, *by_key, _MAX_EDGES),
    )
    replies = [
        (by_key[row["reply_to"]], row["seq"], "reply")
        for row in view.select(
            db,
            predicate=f"AND reply_to IN ({marks})",
            params=tuple(by_key),
            limit=_MAX_EDGES,
        )
    ]
    if not include_similar:
        return list(chain(tagged, replies))
    adjacent = db.execute(
        "SELECT parent,child,'near_topic' FROM topic_links WHERE s=? "
        f"AND (parent IN ({marks}) OR child IN ({marks})) ORDER BY child DESC LIMIT ?",
        (view.s, *by_key.values(), *by_key.values(), _MAX_EDGES),
    )
    return list(chain(tagged, replies, adjacent))


def _read(db, view, ids):
    marks = ",".join("?" for _ in ids)
    return {
        r["seq"]: r
        for r in view.select(db, predicate=f"AND seq IN ({marks})", params=tuple(ids), limit=len(ids))
    }


def _signals(db, view, parts):
    # Index labels may predate the current rules. Recheck the bounded visible originals.
    data = {}
    for row, _ in parts:
        stage = signals.stage(row["body"][:320])
        info = {}
        current = aliases.public_name(db, view, row["actor"])
        if current and current != row["author"]:
            info["current_name"] = current
        if stage != "context":
            info["stage"] = stage
        warning = signals.reaction(row, response_window(db, view, row))
        if warning or stage == "banter":
            info["context_warning"] = warning or "banter"
        if info:
            data[row["seq"]] = info
    return data


def _groups(nodes, edges):
    groups = {seq: {seq} for seq in nodes}
    for a, b, _ in edges:
        group = groups[a] | groups[b]
        for seq in group:
            groups[seq] = group
    seen = set()
    for seq in nodes:
        if seq in seen or len(groups[seq]) <= 1:
            continue
        seen.update(groups[seq])
        yield [node for node in nodes if node in groups[seq]]


@dataclass
class Cards:
    parts: list
    edges: list
    tags: dict
    incomplete: bool

    def annotate(self, result):
        items = result["items"]
        by_id = {row["seq"]: item for (row, _), item in zip(self.parts, items)}
        for n, tags in self.tags.items():
            by_id[n].update(tags)
        topics = []
        for group in _groups(by_id, self.edges):
            refs = {n: by_id[n]["ref"] for n in group}
            links = [
                {"from": refs[a], "to": refs[b], "basis": relation}
                for a, b, relation in self.edges
                if a in refs and b in refs
            ]
            topics.append({"order": list(refs.values()), "links": links})
        if topics:
            result["topics"] = topics
        if self.incomplete:
            result["related_incomplete"] = True
        if items and all(item.get("stage") in {"proposal", "banter"} for item in items):
            result["use"] += "这批原话只有提议、疑问或玩笑，不能据此宣称已经确认。"
        if self.tags or topics:
            result["use"] += GUIDE


def expand(db, view, parts, limit):
    if not parts or not aliases.active(db, view.s):
        return Cards(parts, [], {}, False)
    known = {r["seq"]: (r, relation) for r, relation in parts}
    frontier = [r for r, relation in parts if relation != "nearby"]
    edges = {}
    incomplete = False
    # Only one similarity hop. Its target can still have an explicit cancellation or correction.
    for hop in range(4):
        if not frontier:
            break
        candidates = _links(db, view, frontier, include_similar=hop == 0)
        pending = {i for a, b, _ in candidates for i in (a, b) if i not in known}
        visible = _read(db, view, pending) if pending else {}
        frontier = []
        for a, b, relation in candidates:
            if any(n not in known and n not in visible for n in (a, b)):
                continue
            if (a, b) in edges:
                continue
            for n in (a, b):
                if n in known:
                    continue
                if len(known) >= limit:
                    incomplete = True
                    break
                known[n] = (
                    visible[n],
                    relation if relation in ("near_topic", "reply") else "curated",
                )
                frontier.append(visible[n])
            else:
                edges[a, b] = relation
    incomplete |= bool(frontier)
    keys = {r["key"]: n for n, (r, _) in known.items()}
    for n, (r, _) in known.items():
        if parent := keys.get(r["reply_to"]):
            edges.setdefault((parent, n), "reply")
    ordered = sorted(known.values(), key=lambda pair: (pair[0]["at"], pair[0]["seq"]))
    links = [(a, b, v) for (a, b), v in edges.items()]
    return Cards(ordered, links, _signals(db, view, ordered), incomplete)
