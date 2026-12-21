"""Build a verifiable report from a chronological, scope-filtered evidence stream."""
from __future__ import annotations

import heapq
import math
import re
from array import array
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from ..context.excerpts import clean, clip
from ..context.history import classify
from ..contracts import encode
from ..scheduling.calendar import DAY, display, local
from . import sampling as report_sampling

MAX_SAMPLE = 240


@dataclass(frozen=True)
class Evidence:
    key: str
    actor: str
    text: str
    at: int
    author: str = ""
    kind: str = "text"


@dataclass(frozen=True)
class Sample:
    total: int
    people: int
    characters: int
    hours: tuple[int, ...]
    coverage: tuple[tuple[str, int, int], ...]
    rows: tuple[Evidence, ...]
    formats: dict[str, int]
    links: tuple[tuple[int, int, str], ...] = ()


def _allocate(counts: dict, limit: int) -> dict:
    """One per stratum before weighting remaining capacity by sqrt(population)."""
    keys = sorted(counts)
    result = dict.fromkeys(keys, 0)
    if not keys or not limit:
        return result
    if limit < len(keys):
        for i in range(limit):
            result[keys[i * (len(keys) - 1) // max(1, limit - 1)]] = 1
        return result
    queue = []
    for key in keys:
        result[key] = 1
        if counts[key] > 1:
            heapq.heappush(queue, (1 / math.sqrt(counts[key] - 1), key))
    for _ in range(limit - len(keys)):
        if not queue:
            break
        _, key = heapq.heappop(queue)
        result[key] += 1
        if result[key] < counts[key]:
            heapq.heappush(queue, (result[key] / math.sqrt(counts[key] - 1), key))
    return result


def select(rows: Iterable[Evidence], limit: int = 100) -> Sample:
    """In-memory entry point for evaluation with the same allocation as persisted reports."""
    values = tuple(rows)
    indexed = ((i, r.actor, r.at, *classify(r.kind, r.text)) for i, r in enumerate(values))
    return select_index(indexed, lambda ids: [values[i] for i in ids], limit)


def select_index(index, fetch, limit: int = 100, *, links=()) -> Sample:
    """Count on a covering index. Keep integer positions and read at most limit bodies."""
    if not 8 <= limit <= MAX_SAMPLE:
        raise ValueError("invalid_sample_limit")
    hours = [0] * 24
    people = {}
    characters = 0
    formats = dict.fromkeys(("text", "shares", "media", "stickers"), 0)
    days = Counter()
    buckets = defaultdict(lambda: array("q"))
    speakers = defaultdict(lambda: array("I"))
    for seq, actor, at, category, length in index:
        if not category:
            continue
        day, hour = divmod(at // 3_600_000 + 8, 24)
        days[day] += 1
        hours[hour] += 1
        formats[category] += 1
        speaker = people.setdefault(actor, len(people))
        characters += length
        if category in ("text", "shares"):
            buckets[day, hour].append(seq)
            speakers[day, hour].append(speaker)
    populations = Counter()
    for (day, _), bucket in buckets.items():
        populations[day] += len(bucket)
    visible, weights = report_sampling.in_snapshot(links, buckets)
    quotas = _allocate(populations, limit)
    picked = []
    for day in sorted(quotas):
        slots = {h: len(buckets[day, h]) for h in range(24) if (day, h) in buckets}
        hours_selected = _allocate(slots, quotas[day])
        report_sampling.prefer_hours(buckets, day, hours_selected, weights)
        for hour, n in hours_selected.items():
            picked.extend(report_sampling.pick(buckets[day, hour], speakers[day, hour], n, weights))
    coverage = tuple((local(d * DAY).date().isoformat(), days[d], quotas.get(d, 0)) for d in sorted(days))
    evidence = tuple(fetch(picked))
    if len(evidence) != len(picked):
        raise ValueError("missing_evidence")
    return Sample(sum(hours), len(people), characters, tuple(hours), coverage, evidence, formats,
                  report_sampling.references(visible, picked))


def plain(text, limit):
    """Remove formatting marks from model prose without altering extracted quotes."""
    value = clean(text, limit * 2)
    value = re.sub(r"^#{1,6}\s+", "", value)
    value = re.sub(r"(\*\*|__|~~|`+)(.*?)\1", r"\2", value)
    return value.strip()[:limit]


def material(sample: Sample) -> list:
    aliases = {}
    rows = []
    parents = defaultdict(list)
    for child, parent, relation in sample.links:
        if len(parents[child]) < 2:
            parents[child].append([relation, parent])
    allowance = 18_700 // max(1, len(sample.rows))
    byte_allowance = 57_000 // max(1, len(sample.rows))
    for i, row in enumerate(sample.rows, 1):
        line = [i, display(row.at), aliases.setdefault(row.actor, len(aliases) + 1), ""]
        if i in parents:
            line.append(parents[i])
            if len(encode(line)) + 32 > allowance:
                line.pop()
        body = clean(row.text, None)
        # Allow for JSON escapes and four-byte characters without dropping the last date.
        size = min(len(body), 512, allowance - len(encode(line)))
        while size > 0:
            line[3] = clip(body, size)
            serialized = encode(line)
            if len(serialized) <= allowance and len(serialized.encode("utf8")) <= byte_allowance:
                break
            size = size * 3 // 4
        rows.append(line)
    return rows


def interpret(sample: Sample, start: int, end: int, raw: dict) -> dict:
    """All stats, authors and quotes are computed locally. Only accept known source ordinals."""
    sources = {i: row for i, row in enumerate(sample.rows, 1)}
    topics, quotes = [], []
    if not isinstance(raw, dict):
        raw = {}
    for topic in raw.get("topics", [])[:12] if isinstance(raw.get("topics"), list) else ():
        if not isinstance(topic, dict) or set(topic) - {"kind"} != {"title", "body", "refs"}:
            continue
        kind = topic.get("kind", "discussion")
        if kind not in ("discussion", "decision", "proposal", "todo"):
            continue
        title, body, refs = plain(topic["title"], 24), plain(topic["body"], 160), topic["refs"]
        if not title or not body or not isinstance(refs, list) or not 1 <= len(refs) <= MAX_SAMPLE:
            continue
        if any(type(i) is not int or i not in sources for i in refs):
            continue
        # The model may cite the entire chronology. Resolve names and dates only
        # against this sample, never against an alias supplied in generated text.
        used = [sources[i] for i in sorted(set(refs))]
        names = {}
        for row in used:
            names[row.actor] = clean(row.author, 16) or names.get(row.actor, "群友")
        topics.append({"title": title, "body": body, "kind": kind,
                       "first_at": min(row.at for row in used),
                       "last_at": max(row.at for row in used),
                       "members": list(names.values()), "sources": [row.key for row in used]})
        if len(topics) >= 6:
            break
    for i in raw.get("quotes", [])[:8] if isinstance(raw.get("quotes"), list) else ():
        if type(i) is not int or i not in sources:
            continue
        row = sources[i]
        if row.kind == "text" and 2 <= len(row.text) <= 64 and clean(row.text) == row.text:
            item = {"key": row.key, "text": row.text, "author": clean(row.author, 16) or "群友",
                    "at": display(row.at)}
            if item not in quotes:
                quotes.append(item)
        if len(quotes) >= 4:
            break
    return {"start": start, "end": end, "total": sample.total, "people": sample.people, "characters": sample.characters,
                "hours": list(sample.hours), "formats": sample.formats, "coverage": list(sample.coverage), "topics": topics, "quotes": quotes}


def heading(report):
    start = local(report["start"])
    end = local(report["end"])
    if report.get("period") == "recent":
        return "群聊回顾", f"最近 {report['requested_count']} 条 · 截至 {display(report['end'])}"
    if report.get("period") == "previous_month":
        return "群聊月报", f"{start.year}年{start.month}月"
    if report.get("period") == "yesterday":
        return "群聊日报", f"{start.year}年{start.month}月{start.day}日"
    monday_midnight = start.weekday() == 0 and not any((start.hour, start.minute, start.second, start.microsecond))
    if monday_midnight and report["end"] - report["start"] == 7 * DAY:
        last = local(report["end"] - 1)
        year = f"{last.year}年" if last.year != start.year else ""
        return "群聊周报", (f"{start.year}年{start.month}月{start.day}日 至 "
                          f"{year}{last.month}月{last.day}日")
    title = "群聊日报" if start.date() == end.date() else "群聊回顾"
    return title, f"{display(report['start'])} 至 {display(report['end'])} 前"


def topic_title(topic):
    label = {"todo": "待办", "proposal": "提议", "decision": "结论"}.get(topic["kind"])
    title = topic["title"]
    if not label:
        return title
    body = re.sub(rf"^(?:【{label}】|{label}\s*[：:·｜|—-])\s*", "", title)
    return label + " · " + body if body and body != label else label


def topic_time(topic):
    first, last = local(topic["first_at"]), local(topic["last_at"])
    if first.date() != last.date():
        return f"{first:%m/%d}–{last:%m/%d}"
    if (first.hour, first.minute) != (last.hour, last.minute):
        return f"{first:%m/%d %H:%M}–{last:%H:%M}"
    return f"{first:%m/%d %H:%M}"


def topic_members(topic):
    members = topic.get("members", [])
    names = list(dict.fromkeys(n for n in members if n and n != "群友" and "[已隐藏]" not in n))
    if not names:
        return ""
    shown = [n if len(n) <= 8 else n[:7] + "…" for n in names[:3]]
    suffix = f" 等 {len(members)} 人" if len(shown) < len(members) else ""
    return "参与发言  " + "、".join(shown) + suffix


def no_topics(report):
    if not report["total"]:
        return "这段时间没有可用的群聊记录。"
    if report["quotes"]:
        return "未取得可核实的话题，以下是群友原话。"
    return "本次仅展示统计，未取得可核实的话题。"


def coverage_text(report):
    counts = report["coverage"]
    sampled = sum(n > 0 for _, _, n in counts)
    return f"覆盖 {sampled} / {len(counts)} 个有记录的日期，共取材 {sum(n for _, _, n in counts)} 条"


def as_text(report: dict) -> str:
    title, subtitle = heading(report)
    lines = [f"{title}  {subtitle}",
             f"{report['total']} 条消息 · {report['people']} 人 · {report['characters']} 字"]
    if not report["total"]:
        return "\n".join(lines + ["这段时间没有可用的群聊记录。"])
    lines.append(coverage_text(report))
    if not report["topics"]:
        lines.append(no_topics(report))
    for topic in report["topics"]:
        head = f"{topic_title(topic)}  ·  {topic_time(topic)}"
        lines.append("\n".join(filter(None, (head, topic_members(topic), topic["body"]))))
    for quote in report["quotes"]:
        lines.append(f"“{quote['text']}”  {quote['author']} · {quote['at']}")
    return "\n\n".join(lines)
