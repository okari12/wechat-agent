"""Run snapshots, leases, cancellation and the shared deadline. No external I/O in write locks."""
from __future__ import annotations

from ..activity import dispatch
from ..context.history import LIVE_MS
from ..contracts import Rejected, identity
from ..intake import burst
from ..reporting import sharing as report_sharing
from ..scheduling import alerts
from .storage import policy, trace, valid

RUN_LIMIT = 3
MODEL_LIMIT = 12
LEASE_MS = 120_000
# A renewable step lease never moves the persistent task deadline.
NATIVE_LEASE_MS = 45_000
NATIVE_MS = 90_000
TURN_MS = LIVE_MS
_RESUMABLE = ("waiting_media", "waiting_report", "waiting_voice", "waiting_share", "waiting_target", "waiting_read","waiting_group")
_WAIT_SQL = "(" + ",".join("?" for _ in _RESUMABLE) + ")"


class Deferred(Exception):
    """The run has released its lease and recorded a durable wakeup."""


def outcome(states):
    if not states:
        return "none"
    if "uncertain" in states:
        return "uncertain"
    if all(state == "confirmed" for state in states):
        return "confirmed"
    if "confirmed" in states:
        return "partial"
    if any(state in ("leased", "pending", "submitting") for state in states):
        return "pending"
    return "failed"


def status(db, scope, actor, run_id):
    """Return only bounded codes, timestamps and counters, with no message text."""
    s = scope.key
    policy(db, s)
    row = db.execute(
        "SELECT state,reason,attempts,model_calls,revision FROM runs WHERE s=? AND id=? AND actor=?",
        (s, run_id, actor),
    ).fetchone()
    if row is None:
        raise Rejected("run_not_found")
    timeline = [
        dict(e)
        for e in db.execute(
            "SELECT stage,code,at,tokens_in,tokens_out FROM trace WHERE s=? AND run=? ORDER BY seq",
            (s, run_id),
        )
    ]
    owner = report_sharing.delivery_owner(db, s, run_id) if row["state"] == "committed" else run_id
    delivery = (
        [
            e[0]
            for e in db.execute(
                "SELECT state FROM outbox WHERE s=? AND run=? AND part>=0 ORDER BY part",
                (s, owner),
            )
        ]
        if owner
        else ["cancelled"]
    )
    link = db.execute("SELECT parent FROM run_links WHERE s=? AND child=?", (s, run_id)).fetchone()
    result = outcome(delivery)
    if result == "confirmed" and any(
        t["code"] in ("forward_bundle_fallback", "video_fallback", "voice_fallback", "image_fallback", "file_fallback")
        for t in timeline
    ):
        result = "partial"
    durations = dispatch.timings(timeline, committed=row["state"] == "committed",
                                 confirmed=owner == run_id and outcome(delivery) == "confirmed")
    status = dict(row, trace=timeline, delivery=delivery, outcome=result, parent=link[0] if link else None,
                  timings_ms=durations)
    if any(t["stage"] == "job_failure" for t in timeline):
        notice = db.execute("SELECT state FROM outbox WHERE s=? AND run=? AND part=?",
                            (s, run_id, alerts.NOTICE)).fetchone()
        status["failure_notice"] = notice[0] if notice else "merged"
    return status


def revise(db, run, event, now):
    s, run_id, revision = run["s"], run["id"], run["revision"]
    db.execute("INSERT INTO amendments VALUES(?,?,?,?)", (s, run_id, revision + 1, event))
    db.execute("UPDATE runs SET state='queued',revision=revision+1,decision=NULL,lease=NULL,"
               "until_ms=NULL,ready=?,reason='' WHERE s=? AND id=?", (now, s, run_id))
    db.execute("DELETE FROM media_wait WHERE s=? AND run=?", (s, run_id))
    db.execute("DELETE FROM voice_requests WHERE s=? AND run=? AND mode='quote'", (s, run_id))
    db.execute("DELETE FROM run_links WHERE s=? AND child=?", (s, run_id))
    db.execute("DELETE FROM reports WHERE s=? AND id=?", (s, run_id))
    trace(db, s, run_id, "input", "amended", now)


def inputs(db, run):
    rows = db.execute(
        "SELECT body,excluded,reply_to,1 AS revision,key,seq FROM events WHERE s=? AND key=? "
        "UNION ALL SELECT e.body,e.excluded,e.reply_to,a.revision,e.key,e.seq FROM amendments a "
        "JOIN events e ON e.s=a.s AND e.key=a.event WHERE a.s=? AND a.run=? ORDER BY revision",
        (run["s"], run["event"], run["s"], run["id"]),
    ).fetchall()
    if len(rows) != run["revision"] or any(r["excluded"] for r in rows):
        raise Rejected("access_changed")
    first = burst.bound(db, run, burst.attach(db, run["s"], run["id"], rows[0]))
    if run["request_key"].startswith("voice:"):
        source = db.execute("SELECT transcript FROM voice_sources WHERE s=? AND event=? AND state='done'",
                            (run["s"], run["event"])).fetchone()
        if not source:
            raise Rejected("voice_unavailable")
        first["body"] = source[0]
    return [first, *(dict(row) for row in rows[1:])]


def finish_run(db, row, state, reason, now):
    db.execute("UPDATE runs SET state=?,reason=?,lease=NULL,until_ms=NULL WHERE s=? AND id=?",
               (state, reason, row["s"], row["id"]))
    if state != "queued":
        db.execute("DELETE FROM media_wait WHERE s=? AND run=?", (row["s"], row["id"]))
        db.execute("UPDATE clues SET terms='[]' WHERE s=? AND run=?", (row["s"], row["id"]))
    trace(db, row["s"], row["id"], "run", reason, now)
    if state in ("failed", "expired") and row["job"]:
        alerts.notify(db, row["s"], row["id"], reason, now)


def _expire_runs(db, now):
    # Retry only abandoned generation. Committed work belongs to the outbox.
    stale = db.execute("SELECT * FROM runs WHERE (state='running' AND until_ms<=?) "
                       "OR (state IN ('queued','running') AND deadline<=?)", (now, now)).fetchall()
    for row in stale:
        if row["deadline"] <= now:
            finish_run(db, row, "expired", "deadline", now)
        elif row["attempts"] >= RUN_LIMIT:
            finish_run(db, row, "failed", "attempt_limit", now)
        else:
            finish_run(db, row, "queued", "recovered", now)


def _next_candidate(db, now, lane, *, inline=(None, None)):
    # Rank in each real lane first. Manual workers take the earlier of the two winners.
    return db.execute(
        f"""WITH eligible AS (
        SELECT r.rowid AS seq, r.s, r.ready,
          CASE WHEN w.phase IN ('held','waiting') OR r.reason='waiting_share'
            OR EXISTS (SELECT 1 FROM read_runs n WHERE n.s=r.s AND n.run=r.id AND n.lane='share')
            THEN 'share' ELSE 'chat' END AS queue
        FROM runs r LEFT JOIN task_work w ON w.s=r.s AND w.run=r.id
        WHERE state='queued' AND (ready<=? OR EXISTS (
            SELECT 1 FROM run_links l JOIN runs c ON l.s=c.s AND l.child=c.id
            WHERE l.s=r.s AND l.parent=r.id AND l.kind='candidate' AND l.until_ms=0 AND c.state='queued' AND c.attempts=0))
        AND (attempts<? OR reason IN {_WAIT_SQL})
        AND NOT EXISTS(SELECT 1 FROM task_work busy WHERE w.phase='waiting' AND busy.s=r.s AND busy.phase='held')
        AND NOT EXISTS(SELECT 1 FROM clarification_holds h WHERE h.s=r.s AND h.parent=r.id)
        AND NOT EXISTS(SELECT 1 FROM run_links l JOIN runs p ON l.s=p.s AND l.parent=p.id
            WHERE l.s=r.s AND l.child=r.id AND l.kind='candidate' AND p.state IN ('queued','running'))
        AND NOT EXISTS(SELECT 1 FROM runs other
            WHERE other.s=r.s AND other.job=r.job AND other.state='running')
        AND NOT EXISTS(SELECT 1 FROM runs prev WHERE prev.s=r.s AND prev.actor=r.actor
            AND prev.job IS NULL AND r.job IS NULL AND
            (prev.state='running' OR (prev.state='queued' AND prev.rowid<r.rowid
             AND prev.reason NOT IN {_WAIT_SQL})))
        UNION ALL
        SELECT rowid, s, ?, 'share' FROM runs WHERE s=? AND id=? AND state='running'
        ), ranked AS (
          SELECT e.*, row_number() OVER (PARTITION BY e.queue ORDER BY
            CASE WHEN (SELECT coalesce(max(tick),0)+1 FROM dispatch_turn WHERE lane=e.queue) % 4 = 0
                 THEN 0 ELSE coalesce(d.tick,0) END, e.ready, e.seq) AS position
          FROM eligible e LEFT JOIN dispatch_turn d ON d.s=e.s AND d.lane=e.queue
          WHERE (? IS NULL OR e.queue=?) AND NOT EXISTS (
            SELECT 1 FROM runs a WHERE a.s=d.s AND a.id=d.run AND a.lease=d.lease AND a.state='running')
        )
        SELECT r.*, ranked.queue FROM ranked JOIN runs r ON r.rowid=ranked.seq
        WHERE position=1 ORDER BY ranked.ready, ranked.seq LIMIT 1""",
        (now, RUN_LIMIT, *_RESUMABLE, *_RESUMABLE, now, *inline, lane, lane),
    ).fetchone()


def _record_turn(db, row, lane, token):
    db.execute("""INSERT INTO dispatch_turn(s,lane,tick,run,lease)
                  SELECT ?,?,coalesce(max(tick),0)+1,?,? FROM dispatch_turn WHERE lane=?
                  ON CONFLICT(s,lane) DO UPDATE SET tick=excluded.tick,run=excluded.run,lease=excluded.lease""",
               (row["s"], lane, row["id"], token, lane))


def claim_inline_share(db, run, now):
    """A manual worker can continue only if this live run wins ordinary share dispatch."""
    check_lease(db, run, now)
    key = run["s"], run["id"], run["lease"]
    if db.execute(
        "SELECT 1 FROM dispatch_turn WHERE lane='share' AND s=? AND run=? AND lease=?", key
    ).fetchone():
        return True
    _expire_runs(db, now)
    while True:
        winner = _next_candidate(db, now, "share", inline=key[:2])
        if not winner:
            return False
        if (winner["s"], winner["id"]) == key[:2]:
            break
        if valid(db, winner, now=now):
            return False
        finish_run(db, winner, "cancelled", "access_changed", now)
    # Preserve the chat fairness clock but vacate its lease before admitting another caller.
    if db.execute(
        "UPDATE dispatch_turn SET lease='' WHERE lane='chat' AND s=? AND run=? AND lease=?", key
    ).rowcount != 1:
        raise Rejected("lease_lost")
    _record_turn(db, run, "share", run["lease"])
    return True


def claim_run(db, now, *, lane=None):
    if lane not in (None, "chat", "share"):
        raise ValueError("invalid_lane")
    _expire_runs(db, now)
    while True:
        row = _next_candidate(db, now, lane)
        if not row:
            return None
        if not valid(db, row, now=now):
            finish_run(db, row, "cancelled", "access_changed", now)
            continue
        token = identity()
        resume = row["reason"] in _RESUMABLE
        updated = db.execute(
            "UPDATE runs SET state='running',attempts=attempts+?,lease=?,until_ms=?,reason='' "
            f"WHERE s=? AND id=? AND revision=? AND state='queued' AND (attempts<? OR reason IN {_WAIT_SQL})",
            (int(not resume), token, min(now + LEASE_MS, row["deadline"]),
             row["s"], row["id"], row["revision"], RUN_LIMIT, *_RESUMABLE),
        )
        if updated.rowcount != 1:
            raise Rejected("lease_lost")
        _record_turn(db, row, row["queue"], token)
        if row["attempts"] == 0 and not resume:
            trace(db, row["s"], row["id"], "dispatch", "ready", min(now, row["ready"]))
        wait = dispatch.connection_wait.get()
        if wait and wait[1] > row["ready"]:
            trace(db, row["s"], row["id"], "dispatch", "connection_wait", max(wait[0], row["ready"]))
            trace(db, row["s"], row["id"], "dispatch", "permitted", wait[1])
        trace(db, row["s"], row["id"], "run", "resumed" if resume else "claimed", now)
        native = db.execute("UPDATE read_runs SET started=coalesce(started,?) WHERE s=? AND run=?",
                            (now, row["s"], row["id"])).rowcount
        if native:
            db.execute("UPDATE task_work SET phase='held' WHERE s=? AND run=? AND phase='waiting'",
                       (row["s"], row["id"]))
            db.execute("UPDATE runs SET until_ms=min(deadline,?) WHERE s=? AND id=?",
                       (now + NATIVE_LEASE_MS, row["s"], row["id"]))
        run = dict(db.execute("SELECT * FROM runs WHERE s=? AND id=?", (row["s"], row["id"])).fetchone())
        if native:
            run["read"] = dict(db.execute(
                "SELECT connection,started,tools,checkpoint,lane,coalesce(w.phase='held',0) AS heavy "
                "FROM read_runs n LEFT JOIN task_work w USING(s,run) WHERE n.s=? AND n.run=?",
                (row["s"],row["id"])).fetchone())
        if resume:
            run["resumed_from"] = row["reason"]
        return run


def read_deadline(run):
    """All native steps, including material reads and revisions, share the initial clock."""
    data = run["read"]
    return run["deadline"] if data.get("heavy") else min(data["started"] + NATIVE_MS, run["deadline"])


def reserve_work(db, run, now, limit_ms):
    """Reserve the group's only slot, or checkpoint behind the owner even during its backoff."""
    key = run["s"], run["id"]
    db.execute("INSERT OR IGNORE INTO task_work(s,run,cutoff,quiet) VALUES(?,?,?,1)",
               (*key, run["anchor"] + limit_ms))
    end = db.execute(
        "SELECT min(r.deadline,w.cutoff) FROM task_work w JOIN runs r ON r.s=w.s AND r.id=w.run "
        "WHERE w.s=? AND w.run=?", key,
    ).fetchone()[0]
    if end <= now:
        raise Rejected("budget_exhausted")
    occupied = db.execute("SELECT 1 FROM task_work WHERE s=? AND phase='held' AND run!=?", key).fetchone()
    db.execute("UPDATE task_work SET phase=? WHERE s=? AND run=?", ("waiting" if occupied else "held", *key))
    db.execute("UPDATE runs SET deadline=?,until_ms=min(until_ms,?) WHERE s=? AND id=?", (end, end, *key))
    run["read"]["heavy"], run["deadline"] = True, end
    return not occupied


def renew_step(db, run, now):
    """Only the current owner may extend a live lease. Never move the task deadline."""
    row = check_lease(db, run, now)
    if isinstance(run, dict) and run.get("read"):
        until = min(now + NATIVE_LEASE_MS, row["deadline"])
        db.execute("UPDATE runs SET until_ms=? WHERE s=? AND id=? AND lease=?",
                   (until, run["s"], run["id"], row["lease"]))
        return dict(row, until_ms=until)
    return row


def check_lease(db, run, now):
    row = db.execute("SELECT * FROM runs WHERE s=? AND id=? AND state='running' AND lease=? "
                     "AND revision=? AND until_ms>? AND deadline>?",
                     (run["s"], run["id"], run["lease"], run["revision"], now, now)).fetchone()
    if not row:
        raise Rejected("lease_lost")
    if not valid(db, row, now=now):
        raise Rejected("access_changed")
    if db.execute("SELECT 1 FROM clarification_holds WHERE s=? AND parent=?", (run["s"], run["id"])).fetchone():
        raise Rejected("lease_lost")
    return row


def cancel(db, scope, actor, run_id, now):
    row = db.execute("SELECT * FROM runs WHERE s=? AND id=? AND actor=? AND event IS NOT NULL "
                     "AND state IN ('queued','running')", (scope.key, run_id, actor)).fetchone()
    if not row:
        detached=report_sharing.detach(db,scope.key,run_id,actor)
        if detached is not None:
            if detached:
                trace(db,scope.key,run_id,"delivery","cancelled",now)
            return detached
        # A committed change keeps its receipt in part zero. Later media may still be stopped.
        changed = db.execute(
            "UPDATE outbox SET state='cancelled' WHERE s=? AND run=? AND state IN ('pending','leased') "
            "AND EXISTS (SELECT 1 FROM runs r WHERE r.s=outbox.s AND r.id=outbox.run AND r.actor=? "
            "AND r.event IS NOT NULL AND r.state='committed' AND (r.report_id IS NOT NULL OR "
            "(r.reason IN ('answer','speak','chart','sticker','wordcloud') AND EXISTS "
            "(SELECT 1 FROM read_runs n WHERE n.s=r.s AND n.run=r.id)) OR "
            "(outbox.part>0 AND outbox.kind IN ('image','video','file','forward_bundle') AND EXISTS "
            "(SELECT 1 FROM task_work w WHERE w.s=r.s AND w.run=r.id AND w.phase='done'))))",
            (scope.key, run_id, actor),
        ).rowcount
        if changed:
            trace(db, scope.key, run_id, "delivery", "cancelled", now)
        return bool(changed)
    finish_run(db, row, "cancelled", "user_cancelled", now)
    return True
