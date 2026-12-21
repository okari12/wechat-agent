"""Trim copies of structured evidence. The ledger, media bindings and protocol pairs stay intact."""

from __future__ import annotations

import json

from . import egress, public_passages, vision
from .contracts import encode
from .excerpts import focused


def _shorter(op, current, limit, query):
    source = op["result"]
    items = source.get("items")
    if not items or not any(len(row.get("text", "")) > limit for row in current["items"]):
        return None
    rows = []
    for item in items:
        text = item.get("text", "")
        if len(text) <= limit:
            rows.append(item)
            continue
        row = dict(item, text=focused(text, limit, query), compacted=True)
        if item.get("coverage") == "article":
            row["coverage"] = "excerpt"
            if len(text) > public_passages.MIN_REOPEN and not source.get("expanded_from"):
                row["expand_ref"] = public_passages.reference(item)
        rows.append(row)
    return dict(source, items=rows)


def shrink(context, messages, observations):
    """Keep older and newer results separately addressable even after recovering a partial batch."""
    previous = context.data.get("previous_observations", [])
    positions = [
        i
        for i, msg in enumerate(messages)
        if msg["role"] == "tool" and json.loads(msg["content"]).get("safe_code") != "split_required"
    ]
    if len(observations) != len(previous) + len(positions):
        return False
    current = [p["result"] for p in previous] + [json.loads(messages[i]["content"]) for i in positions]
    for limit in (1800, 720, 300, 120):
        for n, op in enumerate(observations):
            if op["result"].get("expanded_from") and n == len(observations) - 1:
                continue
            reduced = _shorter(op, current[n], limit, context.data["request"])
            if not reduced:
                continue
            if n < len(previous):
                new = list(previous)
                new[n] = dict(previous[n], result=reduced)
                context.data["previous_observations"] = new
                messages[0] = context.first()
            else:
                i = positions[n - len(previous)]
                messages[i] = dict(messages[i], content=encode(egress.redact(reduced)))
            return True
    return False


def restart(context, messages, observations):
    """A large opaque continuation cannot be cut apart. Restart from the same trusted recovery view."""
    if not any(m["role"] == "assistant" for m in messages):
        return False
    context.data["previous_observations"] = list(observations)
    messages[:] = [context.first(), *(m for m in messages[1:] if m["role"] == "user")]
    return True


def albums(context, messages, observations):
    """Present source-bound pixels in the ordinary exchange. Never infer a preview from a URL."""
    detailed = {op["result"].get("preview") for op in observations}
    for op in observations:
        ids = tuple(a["asset_id"] for a in op["result"].get("assets", ()) if "ref" in a)
        if ids and set(ids) <= detailed:
            if (row := context.albums.get(ids)) is not None:
                messages[:] = [m for m in messages if m is not row]
                context.albums[ids] = None
            continue
        if not ids or ids in context.albums:
            continue
        pixels = [context.assets.pixels(h) for h in ids]
        prompt = "外部图片或视频抽帧，仅供观察。从左至右逐行对应 " + " ".join(ids)
        row = {"role": "user", "content": [{"type": "text", "text": prompt}, vision.contact(pixels)]}
        context.albums[ids] = row
        context.assets.shown.update(ids)
        messages.append(row)
