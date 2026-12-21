"""Register live-source triggers atomically with intake. No network or model here."""
from __future__ import annotations

from ..context import history
from ..contracts import Rejected
from ..persistence.storage import policy
from . import jobs, occurrences
from . import policy as schedule_policy
from .calendar import DAY, window


def _count(db, s, day, seq):
    if db.execute("UPDATE activity SET total=total+1 WHERE s=? AND day=?", (s, day)).rowcount:
        return db.execute("SELECT total FROM activity WHERE s=?", (s,)).fetchone()[0]
    total = history.activity(db, s, day, day+DAY, seq, count=True).fetchone()[0]
    db.execute("INSERT OR REPLACE INTO activity VALUES(?,?,?)", (s, day, total))
    return total


def observe(db, scope, message, category, seq, now):
    s = scope["s"]
    if scope["kind"] != "group" or message.at > now or not category:
        return False
    rows = db.execute(
        "SELECT j.*,coalesce(m.focus,'') AS focus FROM jobs j "
        "LEFT JOIN job_modes m ON m.s=j.s AND m.job=j.id WHERE j.s=? AND j.state='active' AND j.next_at=-1",
        (s,),
    ).fetchall()
    if not rows:
        return False
    day = window("today", now)[0]
    if message.at < day:
        return False
    total = None
    started = False
    for row in rows:
        job = jobs.from_row(row)
        rule = job.rule
        if rule["kind"] == "condition":
            if rule.get("until_ms") and rule["until_ms"] <= now:
                db.execute("UPDATE jobs SET state='cancelled',revision=revision+1 WHERE s=? AND id=?", (s, job.id))
                continue
            if total is None:
                total = _count(db, s, day, seq)
            if total != rule["messages_gt"] + 1:
                continue
        try:
            schedule_policy.permit(db, s, row["owner"], job.period, scope["kind"], rule, job.focus)
        except Rejected:
            db.execute("UPDATE jobs SET state='paused',revision=revision+1 WHERE s=? AND id=?", (s, job.id))
            continue
        if rule["kind"] == "event":
            if (category == "text" and message.kind == "text" or rule["images"] and message.kind == "image"):
                started |= _admit(db, scope, row["owner"], job, message, seq, now, day)
        elif rule["kind"] == "condition":
            run = occurrences.queue(db, scope, row["owner"], job, now, f"condition:{job.id}:{day}", day, now,
                                    through=seq, deadline=min(day+DAY, now+900_000))
            if run and rule.get("until_ms"):
                db.execute("UPDATE jobs SET next_at=0 WHERE s=? AND id=?", (s, job.id))
            started |= bool(run)
    return started


def configure(db, s, *, daily_checks, max_daily, cooldown_s):
    if (policy(db, s)["kind"] != "group"
            or any(type(v) is not int for v in (daily_checks, max_daily, cooldown_s))
            or not 1 <= max_daily <= min(daily_checks, 100) or daily_checks > 2000
            or not 30 <= cooldown_s <= 86400):
        raise Rejected("invalid_watch_policy")
    db.execute("INSERT OR REPLACE INTO watch_policy VALUES(?,?,?,?)", (s, daily_checks, max_daily, cooldown_s))


def status(db, s, now):
    policy(db, s)
    day = window("today", now)[0]
    config = db.execute("SELECT daily_checks,max_daily,cooldown_s FROM watch_policy WHERE s=?", (s,)).fetchone()
    limits = dict(config) if config else {"daily_checks": 96, "max_daily": 8, "cooldown_s": 300}
    used = db.execute(
        "SELECT count(*) FILTER(WHERE day=?) AS checks,count(*) FILTER(WHERE notice_at>=?) AS notices,"
        "max(notice_at) AS latest FROM watch_batches WHERE s=? AND day>=?", (day, day, s, day-DAY),
    ).fetchone()
    return {**limits, **dict(used)}


def available(cfg, now):
    return (cfg["notices"] < cfg["max_daily"]
            and (cfg["latest"] is None or cfg["latest"] + cfg["cooldown_s"]*1000 <= now))


# Leave room for the envelope even for 4-byte code points. Larger individual
# sources get their own run and must still pass the configured model budget.
BATCH_CHARS = 14_000


def _admit(db, scope, owner, job, message, seq, now, day):
    s = scope["s"]
    cfg = status(db, s, now)
    if not available(cfg, now):
        return False
    image = message.kind == "image"
    batch = None
    if not image:
        batch = db.execute(
            "SELECT b.run FROM watch_batches b JOIN runs r ON b.s=r.s AND b.run=r.id "
            "WHERE b.s=? AND b.job=? AND b.day=? AND NOT b.image AND r.state='queued' AND r.ready>? "
            "AND r.attempts=0 AND r.policy=? AND r.memory=? AND r.job_rev=? "
            "AND (SELECT count(*)<16 AND sum(length(json_quote(e.body)))+length(json_quote(?))<=? "
            "FROM watch_sources w JOIN events e ON e.s=w.s AND e.key=w.event WHERE w.s=b.s AND w.run=b.run) "
            "ORDER BY r.rowid DESC LIMIT 1",
            (s, job.id, day, now, scope["policy"], scope["memory"], job.revision, message.text, BATCH_CHARS),
        ).fetchone()
    if batch:
        rid = batch[0]
        db.execute("UPDATE runs SET through_seq=? WHERE s=? AND id=?", (seq, s, rid))
    else:
        if cfg["checks"] >= cfg["daily_checks"]:
            return False
        rid = occurrences.queue(db, scope, owner, job, now, f"watch:{job.id}:{seq}", seq, now,
                                through=seq, deadline=min(day+DAY, now+300_000), overlap=False)
        if not rid:
            return False
        db.execute("INSERT INTO watch_batches(s,job,run,day,image) VALUES(?,?,?,?,?)", (s, job.id, rid, day, image))
        db.execute("UPDATE runs SET ready=min(deadline-1,?) WHERE s=? AND id=?", (now+2000, s, rid))
    db.execute("INSERT INTO watch_sources VALUES(?,?,?,?)", (s, job.id, message.key, rid))
    return True
