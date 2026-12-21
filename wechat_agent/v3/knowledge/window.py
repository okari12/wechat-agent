"""A bounded live view with scoped reply references. Never fetch new media for a bystander."""

from __future__ import annotations

from .. import image_index, image_notes
from ..activity import assistant
from ..calendar import display
from ..excerpts import excerpt
from ..recollection.scope import PUBLISHED, Timeline
from . import aliases, signals

LIMIT = 48
GUIDE = (
    "quote.ref 指向当前引用的那句话，沿 reply_to 查被回复的原话。member_ref 只区分本窗口同名成员。"
    "不要在回答中显示编号。缺失引用不能猜测，玩笑不能当真。图片说明只是当时生成的描述，不等于看过当前原图。"
)


def guidance(boundary, nearby):
    if any("ref" in row for row in nearby):
        boundary += GUIDE
    if any(row.get("context_only") for row in nearby):
        boundary += assistant.GUIDE
    return boundary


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


def _rows(db, view, since, media):
    extra = " AND actor=?" if view.only else ""
    values = (view.s, view.reset, view.through, max(view.start, since), view.end, int(media), int(media))
    return db.execute(
        "SELECT seq,key,actor,author,kind,reply_to,at,body FROM events "
        "WHERE s=? AND seq>? AND seq<=? AND at BETWEEN ? AND ? AND NOT excluded AND NOT request "
        "AND origin='live' AND ((category='text' AND kind='text') OR kind='sticker' "
        "OR (? AND kind='image') OR (? AND kind='video')) " + PUBLISHED + extra + " ORDER BY at DESC,seq DESC LIMIT ?",
        (*values, view.only, LIMIT) if view.only else (*values, LIMIT),
    ).fetchall()[::-1]


def nearby(db, run, since, *, extended=True, target="", quote=None):
    view = Timeline.bind(db, run)
    if extended:
        rows = _rows(db, view, since, image_notes.allowed(db, view.s, view.actor))
        captions = _captions(db, view, [r["key"] for r in rows if r["kind"] == "image"])
    else:
        rows = view.select(db, since=since, predicate="AND origin='live'").fetchall()[::-1]
        captions = {}
    # Plain chat retains its 40-row text view. An explicit quote can point to a row already
    # visible there. It cannot expand history, request a caption or bypass a disabled feature.
    links = extended or bool(quote and target and any(row["key"] == target for row in rows))
    rows = assistant.mix(db, dict(run), view, rows, since, LIMIT if extended else 40, target)
    entries, refs, people = [], {}, {}
    parents = []
    previous = None
    for row in rows:
        if isinstance(row, dict) and row.get("context_only"):
            entries.append(row)
            if links:
                parents.append("")
            previous = None
            continue
        name = aliases.clean_name(row["author"], row["actor"])
        if not name and extended:
            name = aliases.public_name(db, view, row["actor"])
        entry = {"speaker": name, "at": display(row["at"]), "requester": row["actor"] == view.actor}
        kind = row["kind"] if extended else "text"
        if kind == "text":
            entry["text"] = excerpt(row["body"], 96)
            if not entry["text"]:
                continue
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
        if kind == "text" and entries and previous == signature:
            entries[-1]["occurrences"] = entries[-1].get("occurrences", 1) + 1
            if links:
                refs[row["key"]] = entries[-1]["ref"]
            continue
        previous = signature if kind == "text" else None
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
