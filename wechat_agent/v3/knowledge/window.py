"""A bounded live view with scoped reply references. Never fetch new media for a bystander."""

from __future__ import annotations

from ..activity import assistant
from ..context.excerpts import excerpt
from ..media import image_index, image_notes
from ..policy.egress import redact
from ..recollection.scope import PUBLISHED, Timeline
from ..scheduling.calendar import display
from . import aliases, signals

LIMIT = 20

# A saved personal note is private even when its evidence began as a public request.
PUBLIC = PUBLISHED + (
    "AND NOT EXISTS(SELECT 1 FROM memory_entries m WHERE m.s=events.s AND m.source_event_id=events.key "
    "AND m.subject_wxid IS NOT NULL) "
    "AND NOT EXISTS(SELECT 1 FROM fact_evidence v JOIN facts f ON f.s=v.s AND f.id=v.fact "
    "AND f.revision=v.revision WHERE v.s=events.s AND v.source=events.key AND NOT f.shared) "
)


def _captions(db, view, keys):
    if not keys:
        return {}
    marks = ",".join("?" for _ in keys)
    rows = db.execute(
        "SELECT n.event,n.caption FROM image_notes n "
        "JOIN media m ON m.s=n.s AND m.event=n.event AND m.ordinal=n.ordinal AND m.sha=n.sha "
        "JOIN media_vectors v ON v.s=m.s AND v.sha=m.sha AND v.version=? "
        "JOIN events r ON r.s=n.s AND r.key=n.request "
        f"WHERE n.s=? AND n.event IN ({marks}) AND n.ordinal=1 AND n.created<=? "
        "AND r.seq>? AND r.seq<=? AND r.at<=? AND NOT r.excluded AND m.state='ready'",
        (image_index.VECTOR, view.s, *keys, view.end, view.reset, view.through, view.end),
    )
    return {r["event"]: excerpt(r["caption"], 96) for r in rows}


def _rows(db, view, since, extended, media):
    extra = " AND actor=?" if view.only else ""
    values = (view.s, view.reset, view.through, max(view.start, since), view.end, extended, media)
    return db.execute(
        "SELECT seq,key,actor,author,kind,reply_to,at,body FROM events "
        "WHERE s=? AND seq>? AND seq<=? AND at BETWEEN ? AND ? AND NOT excluded "
        "AND origin='live' AND ((category='text' AND kind='text') OR (? AND kind='sticker') "
        "OR (? AND kind IN ('image','video'))) " + PUBLIC + extra + " ORDER BY at DESC,seq DESC LIMIT ?",
        (*values, view.only, LIMIT) if view.only else (*values, LIMIT),
    ).fetchall()[::-1]


def nearby(db, run, since, *, extended=True, target="", quote=None, addresses=None, shown=None):
    view = Timeline.bind(db, run)
    rows = _rows(db, view, since, extended, extended and image_notes.allowed(db, view.s, view.actor))
    captions = _captions(db, view, [r["key"] for r in rows if r["kind"] == "image"])
    # An explicit quote can link an existing row, never expand the visible window.
    links = extended or bool(quote and target and any(row["key"] == target for row in rows))
    entries, refs, people = [], {}, {}
    parents = []
    previous = None
    for key, row in assistant.mix(db, dict(run), view, rows, since, LIMIT, target):
        if isinstance(row, dict) and row.get("context_only"):
            if shown is not None and "text" in row:
                shown.add((key, row["text"]))
            entries.append(row)
            if links:
                parents.append("")
            previous = None
            continue
        name = aliases.clean_name(row["author"], row["actor"])
        if not name and extended:
            name = aliases.public_name(db, view, row["actor"])
        entry = {"speaker": name, "at": display(row["at"]), "requester": row["actor"] == view.actor}
        kind = row["kind"]
        if kind == "text":
            entry["text"] = excerpt(redact(row["body"]), 96)
            if not entry["text"]:
                continue
            if shown is not None:
                shown.add((key, entry["text"]))
            if len(row["body"]) > 96:
                entry["excerpt"] = True
            if extended and signals.stage(row["body"][:320]) == "banter":
                entry["context_warning"] = "banter"
        elif kind == "sticker":
            entry["text"] = "[表情包]"
        else:
            entry["text"] = "[图片]" if kind == "image" else "[视频]"
            if caption := captions.get(row["key"]):
                entry["image_description"] = caption
            else:
                entry["missing_description"] = True
        signature = row["actor"], row["author"], row["body"], row["reply_to"]
        address = (addresses or {}).get(row["key"], {})
        if kind == "text" and entries and previous == signature:
            # Fold exact repeats, but never confuse a quoted occurrence with its twin.
            if row["key"] == target or ("msg" not in entries[-1] and not target):
                entries[-1].update(address)
            entries[-1]["occurrences"] = entries[-1].get("occurrences", 1) + 1
            if links:
                refs[row["key"]] = entries[-1]["ref"]
            continue
        previous = signature if kind == "text" else None
        entry.update(address)
        entries.append(entry)
        if not links:
            continue
        entry["ref"] = f"n{len(entries)}"
        entry["member_ref"] = people.setdefault(row["actor"], f"m{len(people) + 1}")
        refs[row["key"]] = entry["ref"]
        parents.append(row["reply_to"])
    for entry, key in zip(entries, parents):
        if not key:
            continue
        if key in refs and refs[key] != entry["ref"]:
            entry["reply_to"] = refs[key]
        else:
            entry["quote_unavailable"] = True
    if quote and target in refs:
        selected = next(e for e in entries if e.get("ref") == refs[target])
        for key in ("ref", "member_ref", "reply_to", "quote_unavailable"):
            if key in selected:
                quote[key] = selected[key]
        if selected["speaker"]:
            quote["author"] = selected["speaker"]
    return entries


def detach_missing(entries, quote=None):
    retained = {item["ref"] for item in entries if "ref" in item}
    if quote and "ref" in quote and quote["ref"] not in retained:
        del quote["ref"]
        quote.pop("member_ref", None)
    for item in [*entries, quote or {}]:
        if "reply_to" in item and item["reply_to"] not in retained:
            del item["reply_to"]
            item["quote_unavailable"] = True
