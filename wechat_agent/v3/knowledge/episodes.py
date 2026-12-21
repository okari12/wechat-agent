"""Construct an attributable topic card from the permitted source rows at read time."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import chain

from ..context.excerpts import clean
from ..contracts import digest, encode
from ..recollection.scope import PUBLISHED
from . import aliases, indexing, signals

GUIDE = (
    "topics 按发言时间列出同话题线索，stage 只描述说法，statement 只代表有人这样说。"
    "near_topic 表示词语相近，不等于引用或定案。核对原话、对象、否定、更正和后续撤销。"
    "context_warning 表示有玩笑、复读或本人否认，不能当真。带缺口的链不能推出结论。"
    "steps 逐段引用原话。proposal 提议，change 改口与理由，open_item 未决，retracted 撤销，banter 玩笑。"
    "conclusion 仅表示该成员明确确认的部分，不包括同句未决项。先核对身份、时序和后续否决，不能据此授权或评人。"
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
        "AND (kind='sticker' OR (kind='text' AND category='text')) " + PUBLISHED + own + " ORDER BY at,seq LIMIT 8",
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
    return list(chain(tagged, replies, adjacent, indexing.provisional(db, view, frontier)))


def _read(db, view, ids):
    marks = ",".join("?" for _ in ids)
    return {
        r["seq"]: r
        for r in view.select(db, predicate=f"AND seq IN ({marks})", params=tuple(ids), limit=len(ids))
    }


def _signals(db, view, parts, links):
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
        # An explicit correction by the original author is not confined to the laughter window.
        if any(
            other["actor"] == row["actor"] and signals.veto(other["body"])
            and (other["at"], other["seq"]) > (row["at"], row["seq"])
            and (other["reply_to"] == row["key"]
                 or (not other["reply_to"] and (row["seq"], other["seq"], "near_topic") in links))
            for other, _ in parts
        ):
            warning = "self_disavowal"
        elif not warning and any(other["seq"] != row["seq"] and other["body"] == row["body"]
                                 and abs(other["at"]-row["at"]) <= 180_000 for other, _ in parts):
            warning = "repetition"
        if info.get("stage") == "statement" and warning:
            info.pop("stage")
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


def _evolution(db, view, parts):
    """Treat the archive as a hint. An obsolete or invalid span cannot change the source's meaning."""
    ids = tuple(row["seq"] for row, _ in parts)
    marks = ",".join("?" for _ in ids)
    saved = {
        (seq, key, actor, version): steps
        for seq, key, actor, version, steps in db.execute(
            "SELECT seq,source_event_id,actor,version,steps FROM topic_steps "
            f"WHERE s=? AND seq IN ({marks})", (view.s, *ids),
        )
    }
    result = {}
    for row, _ in parts:
        seq = row["seq"]
        text = clean(row["body"], None)
        stored = saved.get((seq, row["key"], row["actor"], row["digest"]))
        complete = len(row["body"]) <= indexing.MAX_TEXT
        visible = signals.spans(text) if complete else []
        result[seq] = (visible, complete and stored == encode(visible), row["digest"])
    return result


def _steps(group, by_id, evolution, incomplete):
    steps = []
    for seq in group:
        item = by_id[seq]
        spans, _, _ = evolution[seq]
        if item.get("excerpt"):
            continue
        for kind, lo, hi in spans:
            if kind == "context":
                continue
            if item.get("context_warning"):
                kind = "retracted" if item["context_warning"] == "self_disavowal" else "banter"
            elif kind == "conclusion" and (incomplete or item.get("chain_incomplete")):
                kind = "open_item"
            step = {"ref": item["ref"], "stage": kind}
            if len(spans) > 1 or kind == "change":
                step["text"] = item["text"][lo:hi]
            steps.append(step)
    return steps


@dataclass
class Cards:
    parts: list
    edges: list
    tags: dict
    incomplete: bool
    evolution: dict

    def annotate(self, result):
        items = result["items"]
        by_id = {row["seq"]: item for (row, _), item in zip(self.parts, items)}
        for n, tags in self.tags.items():
            by_id[n].update(tags)
        topics = []
        groups = list(_groups(by_id, self.edges))
        connected = {seq for group in groups for seq in group}
        groups.extend([n] for n in by_id if n not in connected and len(self.evolution.get(n, ([],))[0]) > 1)
        for group in groups:
            refs = {n: by_id[n]["ref"] for n in group}
            links = [
                {"from": refs[a], "to": refs[b], "basis": relation}
                for a, b, relation in self.edges
                if a in refs and b in refs
            ]
            steps = _steps(group, by_id, self.evolution, result.get("related_incomplete") or self.incomplete)
            version = digest([(n, self.evolution[n][2], self.tags.get(n)) for n in group],
                             sorted(e for e in self.edges if e[0] in refs and e[1] in refs))
            topics.append({"order": list(refs.values()), "links": links, "version": version[:16], "steps": steps})
            if not all(self.evolution[n][1] for n in group):
                topics[-1]["raw_fallback"] = True
        if topics:
            result["topics"] = topics
        if self.incomplete:
            result["related_incomplete"] = True
        confirmed = any(step["stage"] == "conclusion" for topic in topics for step in topic["steps"])
        if items and not confirmed and all(item.get("stage") in {"proposal", "banter"} for item in items):
            result["use"] += "这批原话只有提议、疑问或玩笑，不能据此宣称已经确认。"
        if self.tags or topics:
            result["use"] += GUIDE


def expand(db, view, parts, limit):
    if not parts or not aliases.active(db, view.s):
        return Cards(parts, [], {}, False, {})
    known = {r["seq"]: (r, relation) for r, relation in parts}
    frontier = [r for r, relation in parts if relation != "nearby"]
    edges = {}
    incomplete = False
    # Follow one further refinement, then only explicit replies or curated relations.
    for hop in range(4):
        if not frontier:
            break
        candidates = _links(db, view, frontier, include_similar=hop < 2)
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
    # A similarity hint is undirected. Orient it by utterance time, also for late arrivals.
    rank = {r["seq"]: index for index, (r, _) in enumerate(ordered)}
    links = []
    for (a, b), relation in edges.items():
        if relation == "near_topic" and rank[a] > rank[b]:
            if (b, a) in edges:
                continue
            a, b = b, a
        links.append((a, b, relation))
    return Cards(ordered, links, _signals(db, view, ordered, links), incomplete, _evolution(db, view, ordered))
