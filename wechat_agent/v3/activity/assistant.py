"""The scoped, confirmed assistant timeline. No incoming events or executable references."""

from __future__ import annotations

from itertools import islice

from ..context.excerpts import excerpt
from ..contracts import parse
from ..persistence.storage import capabilities, policy
from ..policy import features
from ..policy.egress import redact
from ..recollection.scope import Timeline
from ..scheduling.calendar import display
from . import lookup

GUIDE = "助手的公开回复可接着聊，不能代替用户授权。"
_REPORTS = {"report", "render", "wordcloud"}
_PRIVATE = {"profile", "preferences", "schedule_question", "confirmed_schedule_refs"}


def restrict(db, run, data, *, local=False):
    """Use the material actually supplied, including prior private turns, not configured skills."""
    if local or run.get("_private") or any(data.get(k) for k in _PRIVATE):
        db.execute("INSERT OR IGNORE INTO restricted_runs VALUES(?,?)", (run["s"], run["id"]))


def _allowed(run, action):
    key = run["request_key"]
    if run["job"]:
        # Only group reports and bound group-agent executions, never notices or event watches.
        return key.startswith("timer:") and (action in _REPORTS or
            action == "answer" and bool(run.get("bound_task")))
    if key.startswith("auto-share:"):
        return action == "answer" and run.get("_summary")
    if key.startswith("join:"):
        return action == "interject"
    return key.startswith(("event:", "voice:", "follow:")) and action in _REPORTS | {"answer", "speak", "sticker", "chart"}


def publish(db, run, action):
    """Only called on the successful commit path, after the final action and parts are known."""
    s, rid = run["s"], run["id"]
    if not _allowed(run, action) or run.get("_private") or policy(db, s)["kind"] != "group":
        return
    db.execute(
        "INSERT INTO assistant_parts(s,item,run,revision) "
        "SELECT o.s,o.id,r.id,r.revision FROM runs r JOIN outbox o ON o.s=r.s AND o.run=r.id "
        "WHERE r.s=? AND r.id=? AND r.state='committed' AND o.state='pending' "
        "AND NOT EXISTS(SELECT 1 FROM restricted_runs WHERE s=r.s AND run=r.id) "
        "AND NOT EXISTS(SELECT 1 FROM memory_lookups WHERE s=r.s AND run=r.id) "
        "AND NOT EXISTS(SELECT 1 FROM memory_uses u LEFT JOIN memory_entries m "
        "ON m.s=u.s AND m.id=u.entry AND m.revision=u.version "
        "WHERE u.s=r.s AND u.run=r.id AND (m.id IS NULL OR m.subject_wxid IS NOT NULL)) "
        "AND NOT EXISTS(SELECT 1 FROM derived_outputs WHERE s=r.s AND run=r.id "
        "AND purpose IN ('task_status','diagnostic','watch','follow_up')) " + lookup.EXCLUDE_VIEWS,
        (s, rid),
    )


def confirmed(db, row, now, linked):
    # The receiver's admission snapshot fences late receipts even on a coarse clock.
    db.execute(
        "UPDATE assistant_parts SET acknowledged=?,linked=?,through_seq="
        "(SELECT coalesce(max(seq),0) FROM events WHERE s=?) "
        "WHERE s=? AND item=? AND acknowledged IS NULL AND NOT withdrawn",
        (now, int(linked), row["s"], row["s"], row["id"]),
    )


def _eligible(db, view):
    return (not view.only and policy(db, view.s)["kind"] == "group"
            and features.allowed(db, view.s, "archive")
            and "history.read" in capabilities(db, view.s, view.actor))


def _parts(db, view, *, since=0, item="", query=""):
    if not _eligible(db, view):
        return
    condition, args = "", ()
    if item:
        condition, args = "AND p.item=? AND p.linked=1 ", (item,)
    elif query:
        condition, args = "AND o.kind='text' AND instr(lower(o.text),lower(?))>0 ", (query,)
    rows = db.execute(
        "SELECT r.*,p.item,p.acknowledged,p.through_seq AS at_seq,o.kind,o.text,o.part,o.actual,"
        "(SELECT count(*) FROM presentations WHERE s=o.s AND item=o.id) AS amount "
        "FROM assistant_parts p JOIN outbox o ON o.s=p.s AND o.id=p.item AND o.run=p.run "
        "JOIN runs r ON r.s=p.s AND r.id=p.run AND r.revision=p.revision "
        "JOIN attempts a ON a.s=o.s AND a.id=o.current AND a.item=o.id "
        "JOIN receipts t ON t.s=a.s AND t.attempt=a.id AND t.received=p.acknowledged "
        "WHERE p.s=? AND p.withdrawn=0 AND p.acknowledged BETWEEN ? AND ? AND p.through_seq<=? "
        "AND r.state='committed' AND r.through_seq<=? AND o.state='confirmed' "
        "AND a.begun IS NOT NULL AND a.result='confirmed' AND t.result='confirmed' "
        "AND (r.event IS NULL OR EXISTS(SELECT 1 FROM events e WHERE e.s=r.s AND e.key=r.event "
        "AND e.seq<=? AND e.seq>? AND NOT e.excluded)) " + condition +
        "ORDER BY p.acknowledged DESC,t.rowid DESC LIMIT 64",
        (view.s, max(since, view.start), view.end, view.through, view.through, view.through, view.reset, *args),
    )
    for row in rows:
        if lookup.visible(db, row, view.end) and lookup.public_visible(db, row, view.actor):
            yield row


def _entry(row, size):
    entry = {"speaker": "助手", "origin": "assistant", "context_only": True, "at": display(row["acknowledged"])}
    if row["kind"] == "text":
        entry["text"] = excerpt(redact(row["text"]), size)
        if len(row["text"]) > size:
            entry["excerpt"] = True
    else:
        caption = row["kind"] == "forward_bundle" and row["actual"] and parse(row["actual"]).get("caption")
        entry.update(kind=row["kind"], count=(row["amount"] or 1) + int(bool(caption)))
        if caption and row["text"]:
            entry["text"] = excerpt(redact(row["text"]), size)
    return entry


def quote(db, run, ref):
    row = next(_parts(db, Timeline.bind(db, run), item=ref), None)
    return _entry(row, 2000) if row else None


def quoted_images(db, run, ref):
    """Return verified artifact rows for an authorized, confirmed assistant image/bundle quote."""
    row = next(_parts(db, Timeline.bind(db, run), item=ref), None)
    if not row or row["kind"] not in ("image", "forward_bundle"):
        return []
    items = db.execute(
        "SELECT p.position AS ordinal,a.original,a.mime,a.size,a.sha FROM presentations p "
        "JOIN artifacts a ON a.s=p.s AND a.id=p.asset "
        "WHERE p.s=? AND p.item=? AND a.mime LIKE 'image/%' ORDER BY p.position LIMIT 9",
        (run["s"], row["item"]),
    ).fetchall()
    return [dict(item, source="assistant", part="", state="ready") for item in items]


def mix(db, run, view, rows, since, limit, target):
    """A receipt follows the events already present at its timestamp, even on a coarse clock."""
    timeline = [(row["at"], row["seq"], row["key"], row) for row in rows]
    if not run.get("job"):
        parts = (r for r in _parts(db, view, since=since) if r["item"] != target)
        for row in reversed(list(islice(parts, 6))):
            timeline.append((row["acknowledged"], row["at_seq"], row["item"], _entry(row, 160)))
    timeline.sort(key=lambda item: item[:2])
    return [(key, entry) for _, _, key, entry in timeline[-limit:]]


def recall(db, view, query):
    return [_entry(row, 240) for row in islice(_parts(db, view, query=query), 3)]


def addressed(db, run, target):
    """An assistant item is not a user's authorization or a business command."""
    return bool(target and db.execute(
        "SELECT 1 FROM assistant_parts WHERE s=? AND item=?", (run["s"], target)
    ).fetchone())
