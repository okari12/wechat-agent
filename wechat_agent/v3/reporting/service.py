"""Prepare a report once per run and reuse it for both image and text delivery."""
from __future__ import annotations

import json

from ..context.history import activity, recent, relations, selected, timeline
from ..contracts import Rejected, encode, parse
from ..host.skills import ANALYZE
from ..persistence.runtime import Deferred, check_lease, finish_run, inputs
from ..persistence.storage import capabilities, policy, trace
from ..policy import features
from ..scheduling.calendar import PERIODS, window
from . import sharing as report_sharing
from .reports import Evidence, interpret, material, select_index


def previous(db, run, ref, *, pending=False):
    s = run["s"]
    bound = db.execute(
        "SELECT parent FROM run_links WHERE s=? AND child=? AND kind IN ('report','after')", (s, run["id"]),
    ).fetchone()
    parent = bound[0] if bound else ""
    prev = db.execute(
        "SELECT p.id,p.data,o.state,r.id AS parent,base.through_seq,base.request_key FROM reports p "
        "JOIN runs base ON base.s=p.s AND base.id=p.id "
        "JOIN runs r ON r.s=p.s AND r.report_id=p.id "
        "LEFT JOIN current_report_requests q ON q.s=r.s AND q.run=r.id "
        "JOIN outbox o ON o.s=r.s AND o.run=coalesce(q.leader,r.id) AND o.part=0 AND NOT coalesce(q.detached,0) "
        "WHERE p.s=? AND r.actor=? AND p.memory=? AND r.policy=? AND r.access=? AND r.state='committed' "
        "AND (?='' OR r.id=?) AND ((?='' AND r.anchor>=? AND r.through_seq>=coalesce("
        "(SELECT through_seq FROM conversation_resets WHERE s=r.s AND actor=r.actor),0)) "
        "OR r.event=? OR o.id=? OR (?!='' AND r.id=?)) "
        "AND r.rowid<(SELECT rowid FROM runs WHERE s=? AND id=?) ORDER BY r.rowid DESC LIMIT 1",
        (s, run["actor"], run["memory"], run["policy"], run["access"], parent, parent, ref,
         run["anchor"] - 30 * 60_000, ref, ref, parent, parent, s, run["id"]),
    ).fetchone()
    if not prev or (prev["state"] != "confirmed" and not (pending and prev["state"] in (
            "pending", "leased", "submitting"))):
        return None
    return prev


def require_source(app, run):
    """Bind the exact preceding delivery once, even if it has not been confirmed yet."""
    s, rid = run["s"], run["id"]
    with app.store.write() as db:
        now = app.clock()
        check_lease(db, run, now)
        features.require(db, s, "group_insights")
        ref = next((e["reply_to"] for e in reversed(inputs(db, run)) if e["reply_to"]), "")
        source = previous(db, run, ref, pending=True)
        if not source:
            raise Rejected("no_report")
        link = db.execute("SELECT until_ms FROM run_links WHERE s=? AND child=?", (s, rid)).fetchone()
        until = link[0] if link and link[0] else min(now + 60_000, run["deadline"] - 1000)
        db.execute("INSERT OR REPLACE INTO run_links VALUES(?,?,?,'report',?)", (s, rid, source["parent"], until))
        if source["state"] == "confirmed":
            return source
        if now >= until:
            raise Rejected("no_report")
        db.execute("UPDATE runs SET ready=? WHERE s=? AND id=?", (until, s, rid))
        finish_run(db, run, "queued", "waiting_report", now)
    raise Deferred()


def build_report(store, clock, infer, run, args):
    s = run["s"]
    with store.read() as db:
        check_lease(db, run, clock())
        if "history.read" not in capabilities(db, s, run["actor"]) or policy(db, s)["kind"] != "group":
            raise Rejected("report_forbidden")
        if args["action"] == "render":
            if set(args) - {"action", "theme"} or args.get("theme", "paper") not in ("paper", "ink"):
                raise Rejected("invalid_arguments")
            ref = next((e["reply_to"] for e in reversed(inputs(db, run)) if e["reply_to"]), "")
            prev = previous(db, run, ref)
            if not prev:
                raise Rejected("no_report")
            return json.loads(prev["data"]), prev["id"]
        period, count = args.get("period"), args.get("count")
        keys = {"action", "period", "format", "focus"}
        if period == "recent":
            if type(count) is not int or not 1 <= count <= 1000:
                raise Rejected("invalid_count")
            keys.add("count")
        elif period not in PERIODS:
            raise Rejected("invalid_period")
        if (set(args) - keys or args.get("focus", "summary") not in ("tasks", "summary")
                or args.get("format", "text") not in ("image", "text")):
            raise Rejected("invalid_arguments")
        # A staged report survives a crash while rendering. Only D6 sets the visible run pointer.
        cached = db.execute("SELECT data FROM reports WHERE s=? AND id=? AND memory=?",
                            (s, run["id"], run["memory"])).fetchone()
        if cached:
            return json.loads(cached["data"]), run["id"]
        if period == "recent":
            end = run["anchor"]
            index = recent(db, s, end, run["through_seq"], count)
            start = index[0]["at"] if index else end
        elif run["request_key"].startswith("condition:"):
            start, end = window(period, run["anchor"])
            end += 1
            index = activity(db, s, start, end, run["through_seq"])
        else:
            start, end = window(period, run["anchor"])
            index = timeline(db, s, start, end, run["through_seq"])
        links = relations(db, s, start, end, run["through_seq"])
        shared = report_sharing.Snapshot() if (run["request_key"].startswith("event:") and not run["job"]) else None
        if shared:
            index=shared.stream(index)
        sample = select_index(index, lambda ids: (Evidence(*r) for r in selected(db, s, ids)), links=links)
        if shared:
            fingerprint=shared.key(run,args,start,end,sample,capabilities(db,s,run["actor"]))
    if shared:
        owner=report_sharing.join(store,clock,run,fingerprint)
        if owner!=run["id"]:
            return None,owner
    analysis = {}
    if sample.rows:
        try:
            prompt = ANALYZE
            if args.get("focus") == "tasks":
                prompt += "\n最后单列有明确依据的待办，缺少负责人或日期时不要代填。"
            analysis = parse(infer(run, "analysis", prompt, material(sample)))
        except Rejected as exc:
            if str(exc) not in ("invalid_output", "duplicate_field", "invalid_number", "model_unavailable"):
                raise
    report = interpret(sample, start, end, analysis)
    report["period"] = period
    if period == "recent":
        report["requested_count"] = count
    if args.get("focus") == "tasks":
        report["topics"].sort(key=lambda item: item["kind"] == "todo")
    with store.write() as db:
        now = clock()
        check_lease(db, run, now)
        db.execute("INSERT INTO reports VALUES(?,?,?,?)", (s, run["id"], run["memory"], encode(report)))
        trace(db, s, run["id"], "report", "staged", now)
    return report, run["id"]
