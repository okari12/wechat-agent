"""Paired blind review. Only the review packet and its attachments go to the reviewer."""

import hashlib
import re
from random import SystemRandom

from . import FLOOR, KINDS
from .fixed import ANCHOR, ARTICLE, STYLE, Case, encode

DIMENSIONS = ("intent", "evidence", "dates", "tone", "readability")


def material(cid):
    match = re.fullmatch(r"([a-z]+)-([0-9]{3})", cid)
    if not match or match[1] not in KINDS:
        raise ValueError("invalid_case")
    case = Case(match[1], int(match[2]))
    source = {
        "chat": "保留原有时间和事项。",
        "links": ARTICLE,
        "media": "刚才的原图为纯红色正方形。",
        "tools": f"每月{case.day}号，默认上午九点，提醒发月报。",
        "reports": [[n, t, ms] for _, _, n, t, ms in case.history],
    }
    return {"time": ANCHOR.isoformat(), "style": STYLE, "request": case.prompt, "source": source[case.kind]}


def _shown(row):
    kind = row["case_id"].split("-")[0]
    messages = row["messages"]
    ok = row["confirmed"] and bool(messages) and row["checks"].get("tools_ok", True)
    if kind == "tools":
        ok = ok and row["checks"]["job"]
    if kind == "reports":
        ok = ok and row["checks"].get("history") and any(m["kind"] == "image" for m in messages)
    if kind == "links":
        ok = ok and row["checks"].get("fetch") and row["checks"].get("page") and row["checks"].get("review")
    if kind == "media":
        ok = ok and row["checks"].get("picture")
    return {"messages": messages, "verified": bool(ok)}


def _digest(item, side):
    return hashlib.sha256(encode([item, side]).encode()).hexdigest()


def build(baseline, candidate, *, rng=None):
    """Balance sides. Execution order, token count and filenames never decide which side is shown first."""
    rng = rng or SystemRandom()
    by_id = [{r["case_id"]: r for r in rows} for rows in (baseline, candidate)]
    if (
        not baseline
        or len(baseline) != len(candidate)
        or len(by_id[0]) != len(baseline)
        or by_id[0].keys() != by_id[1].keys()
    ):
        raise ValueError("unpaired_cases")
    ids = sorted(by_id[0])
    rng.shuffle(ids)
    sides = ["A", "B"] * (len(ids) // 2) + ([rng.choice(["A", "B"])] if len(ids) % 2 else [])
    rng.shuffle(sides)
    packet, key = {}, {}
    for cid, side in zip(ids, sides):
        left, right = [m[cid] for m in by_id]
        a, b = (right, left) if side == "A" else (left, right)
        packet[cid] = dict(material(cid), A=_shown(a), B=_shown(b))
        key[cid] = {"candidate": side, "digest": _digest(packet[cid], side)}
    return packet, key


def _counter():
    return {"wins": 0, "ties": 0, "losses": 0}


def _category():
    return dict(
        _counter(), critical=[], failed=[], unresolved=[], sample_count=0, **{name: _counter() for name in DIMENSIONS}
    )


def score(pairs, key, votes):
    if not key or key.keys() != pairs.keys() or key.keys() != votes.keys():
        raise ValueError("missing_reviews")
    groups = {}
    for cid, entry in key.items():
        side, item, vote = entry["candidate"], pairs[cid], votes[cid]
        if side not in ("A", "B") or entry["digest"] != _digest(item, side):
            raise ValueError("changed_pair")
        if not isinstance(vote, dict) or set(vote) != {"ratings", "critical", "note"}:
            raise ValueError("invalid_review")
        ratings, critical = vote["ratings"], vote["critical"]
        if (
            not isinstance(ratings, list)
            or len(ratings) != len(DIMENSIONS)
            or not all(r in ("A", "B", "=") for r in ratings)
            or not isinstance(critical, list)
            or not all(c in ("A", "B") for c in critical)
            or len(critical) != len(set(critical))
            or not isinstance(vote["note"], str)
            or not vote["note"].strip()
        ):
            raise ValueError("invalid_review")
        group = groups.setdefault(cid.split("-")[0], _category())
        other = "A" if side == "B" else "B"
        group["sample_count"] += 1
        if side in critical:
            group["critical"].append(cid)
        if not item[side]["verified"]:
            group["failed"].append(cid)
        margin = 0
        for name, winner in zip(DIMENSIONS, ratings):
            outcome = "ties" if winner == "=" else "wins" if winner == side else "losses"
            group[name][outcome] += 1
            margin += {"ties": 0, "wins": 1, "losses": -1}[outcome]
        if not item[side]["verified"] or side in critical:
            if not item[other]["verified"] or other in critical:
                group["unresolved"].append(cid)
                continue
            margin = -1
        elif not item[other]["verified"] or other in critical:
            margin = 1
        group["wins" if margin > 0 else "losses" if margin < 0 else "ties"] += 1
    for group in groups.values():
        group["insufficient"] = group["sample_count"] - len(group["unresolved"]) < FLOOR
    return groups
