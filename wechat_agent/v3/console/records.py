"""Read bounded projections. No raw payload, model output, URL, attempt, lease or actor in traces."""
from __future__ import annotations

from ..activity.projection import agent_action
from ..contracts import Rejected
from ..delivery import devices
from ..persistence import runtime
from ..policy import metering
from ..scheduling.calendar import window

PAGE = 30
MAX_ROW = 2**63-1


def _cursor(args):
    before = args.get("before", MAX_ROW)
    if set(args) - {"before"} or type(before) is not int or not 1 <= before <= MAX_ROW:
        raise Rejected("invalid_cursor")
    return before


def _page(rows):
    items = [dict(r) for r in rows]
    return {"items": items[:PAGE], "before": items[PAGE-1]["cursor"] if len(items) > PAGE else None}


def history(db, s, args, *, images=False):
    batch = _page(db.execute(
        "SELECT seq AS cursor,body AS text,author,at,kind FROM events "
        "WHERE s=? AND seq<? AND NOT excluded ORDER BY seq DESC LIMIT ?",
        (s, _cursor(args), PAGE+1)))

    if images:
        for item in batch["items"]:
            item["images"] = [r[0] for r in db.execute(
                "SELECT ordinal FROM events e JOIN media m ON m.s=e.s AND m.event=e.key "
                "WHERE e.s=? AND e.seq=? AND m.state='ready' ORDER BY ordinal", (s, item["cursor"]))]
    return batch


def _outcome(db, s, run, items):
    overall = runtime.outcome([item["state"] for item in items])
    if overall == "confirmed" and len(items) > 1 and db.execute(
            "SELECT 1 FROM trace WHERE s=? AND run=? AND code IN ('image_fallback','video_fallback')",
            (s, run)).fetchone():
        return "partial"
    return overall


def _delivery(db, s, rid):
    return [dict(r) for r in db.execute(
        "SELECT part,kind,state,attempts,ready,expires FROM outbox WHERE s=? AND run=? ORDER BY part", (s, rid))]


def runs(db, s, args):
    batch = _page(db.execute(
        "SELECT rowid AS cursor,id,anchor,state,reason,attempts,model_calls,job,job IS NOT NULL AS scheduled "
        "FROM runs WHERE s=? AND rowid<? ORDER BY rowid DESC LIMIT ?", (s, _cursor(args), PAGE+1)))
    for item in batch["items"]:
        rid = item["id"]
        if label := agent_action(db, s, rid, item.pop("job"), item["reason"]):
            item["agent_action"] = label
        item["outcome"] = _outcome(db, s, rid, _delivery(db, s, rid))
    return batch


def trace(db, s, rid):
    row = db.execute(
        "SELECT id,state,reason,attempts,model_calls,revision,policy,memory,anchor,ready,deadline,job,job_rev,"
        "occurrence FROM runs WHERE s=? AND id=?", (s, rid)).fetchone()
    if not row:
        raise Rejected("unavailable")
    links = [dict(r) for r in db.execute(
        "SELECT parent,child,kind FROM run_links WHERE s=? AND (child=? OR parent=?) LIMIT 60", (s, rid, rid))]
    parts = _delivery(db, s, rid)
    entries = [dict(r) for r in db.execute(
        "SELECT stage,code,at,tokens_in,tokens_out FROM trace WHERE s=? AND run=? ORDER BY seq LIMIT 512", (s, rid))]
    previous = row["anchor"]
    for item in entries:
        item["elapsed_ms"] = max(0, item["at"]-previous)
        previous = item["at"]
    return dict(row, agent_action=agent_action(db, s, rid, row["job"], row["reason"]),
                links=links, delivery=parts, trace=entries, outcome=_outcome(db, s, rid, parts),
                metering=metering.summary(db, s, row["anchor"], run=rid))


def overview(db, s, now):
    adapter = db.execute("SELECT * FROM adapter_sessions WHERE s=? ORDER BY seen DESC LIMIT 1", (s,)).fetchone()
    fresh = devices._fresh(adapter, now)
    state = {"fresh": fresh, "receiving": bool(fresh and adapter["read"] == "ok")}
    if adapter:
        state.update({k: adapter[k] for k in ("read", "desktop", "seen", *devices.COUNTERS)})
    state["ready"] = bool(state["receiving"] and adapter["desktop"] == "ready")
    start, _ = window("today", now)
    inbound = db.execute("SELECT count(*) FROM events WHERE s=? AND received>=? AND origin='live'", (s, start))
    usage = metering.summary(db, s, now)
    queue = db.execute("SELECT state,count(*) FROM runs WHERE s=? AND state IN ('queued','running') GROUP BY state", (s,))
    outbox = db.execute("SELECT state,count(*) FROM outbox WHERE s=? AND (ready>=? OR "
                        "state IN ('leased','pending','submitting','uncertain')) GROUP BY state", (s, start))
    events = db.execute(
        "SELECT e.seq,e.at,e.received,e.origin,e.kind,e.category,e.request,coalesce(r.id,f.run,a.run) AS run,"
        "CASE WHEN e.origin='history' THEN 'history' WHEN f.run IS NOT NULL THEN 'fragment' "
        "WHEN a.run IS NOT NULL THEN 'amendment' WHEN r.id IS NULL THEN 'archived' "
        "WHEN r.request_key LIKE 'auto-share:%' THEN 'auto_share' WHEN r.request_key LIKE 'join:%' THEN 'join' "
        "WHEN r.request_key LIKE 'ambient:%' THEN 'ambient' ELSE 'direct' END AS route "
        "FROM events e LEFT JOIN runs r ON r.s=e.s AND r.event=e.key "
        "LEFT JOIN fragments f ON f.s=e.s AND f.event=e.key LEFT JOIN amendments a ON a.s=e.s AND a.event=e.key "
        "WHERE e.s=? AND NOT e.excluded ORDER BY e.seq DESC LIMIT 12", (s,))
    return {"adapter": state, "inbound": inbound.fetchone()[0], "queue": dict(queue), "outbox": dict(outbox),
            "recent": [dict(r) for r in events], "input": usage["input"], "output": usage["output"],
            "calls": usage["calls"], "metering": usage}
