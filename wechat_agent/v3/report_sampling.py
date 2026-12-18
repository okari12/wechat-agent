"""Prefer related evidence inside an existing time quota. Only work with local sequence numbers."""

from collections import defaultdict
from itertools import chain

# A direct correction or confirmation carries more information than a plain reply.
WEIGHTS = {"superseded": 6, "confirmed": 5, "rejected": 5, "outcome": 5, "verified": 4, "proposal": 3, "reply": 2}


def in_snapshot(links, buckets):
    edges = [(p, c, kind) for p, c, kind in links if p != c and kind in WEIGHTS]
    if not edges:
        return (), {}
    endpoints = {seq for p, c, _ in edges for seq in (p, c)}
    endpoints.intersection_update(chain.from_iterable(buckets.values()))
    visible = [(p, c, kind) for p, c, kind in edges if p in endpoints and c in endpoints]
    weights = {}
    for p, c, kind in visible:
        weights[p] = max(weights.get(p, 0), WEIGHTS[kind] - 1)
        weights[c] = max(weights.get(c, 0), WEIGHTS[kind])
    return visible, weights


def prefer_hours(buckets, day, hours, weights):
    """Trade a busy day's least useful slot, never take a slot from another day."""
    if not weights or not any(hours.values()) or all(hours.values()):
        return
    priority = {h: max(weights.get(seq, 0) for seq in buckets[day, h]) for h in hours}
    for target in sorted((h for h in hours if not hours[h] and priority[h]), key=priority.get, reverse=True):
        donor = min((h for h in hours if hours[h]), key=lambda h: (priority[h], abs(h - target)))
        if priority[donor] >= priority[target]:
            break
        hours[donor] -= 1
        hours[target] += 1


def pick(bucket, speakers, count, weights):
    """Protect evidence chains, then spread remaining slots across speakers and time."""
    if count >= len(bucket):
        return bucket
    if not count:
        return ()
    regular = [i * (len(bucket) - 1) // max(1, count - 1) for i in range(count)]
    chosen = set()
    if weights:
        ranked = sorted(
            (i for i, n in enumerate(bucket) if n in weights), key=lambda i: (weights[bucket[i]], i), reverse=True
        )
        chosen.update(ranked[: min(count, max(2, count // 2))])
    actors = {speakers[i] for i in chosen}
    for i in chain(regular, range(len(bucket))):
        if len(chosen) == count:
            break
        if speakers[i] not in actors:
            chosen.add(i)
            actors.add(speakers[i])
    for i in regular:
        if len(chosen) == count:
            break
        chosen.add(i)
    return [bucket[i] for i in sorted(chosen)]


def references(visible, picked):
    """Map both endpoints back to the exact ordinals sent to the model."""
    if not visible:
        return ()
    indexes = {n: i for i, n in enumerate(picked, 1)}
    links = defaultdict(dict)
    for p, c, kind in visible:
        if p in indexes and c in indexes:
            prior = links[indexes[c]].get(indexes[p])
            if not prior or WEIGHTS[kind] > WEIGHTS[prior]:
                links[indexes[c]][indexes[p]] = kind
    return tuple(
        (child, parent, kind)
        for child, parents in sorted(links.items())
        for parent, kind in sorted(parents.items(), key=lambda pair: (WEIGHTS[pair[1]], pair[0]), reverse=True)
    )
