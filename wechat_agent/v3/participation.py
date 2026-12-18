"""Explicit per-room opt-in, scoped admission and held conversation slots."""
from __future__ import annotations

from . import burst
from .calendar import window
from .contracts import Rejected
from .storage import policy, trace


def candidate(run):
    return run["request_key"].startswith("join:")


def configure(db, s, now, *, free=False, echo=False, bubble=False, cooldown_s=180, max_daily=8, quiet_s=3600):
    if (policy(db, s)["kind"] != "group" or any(type(x) is not bool for x in (free, echo, bubble))
            or type(cooldown_s) is not int or not 10 <= cooldown_s <= 86400
            or type(max_daily) is not int or not 1 <= max_daily <= 500
            or type(quiet_s) is not int or not 60 <= quiet_s <= 86400):
        raise Rejected("invalid_participation")
    if not db.execute(
        "INSERT INTO participation VALUES(?,?,?,?,?,?,?) ON CONFLICT(s) DO UPDATE SET "
        "free=excluded.free,echo=excluded.echo,bubble=excluded.bubble,cooldown_s=excluded.cooldown_s,"
        "max_daily=excluded.max_daily,quiet_s=excluded.quiet_s "
        "WHERE (free,echo,bubble,cooldown_s,max_daily,quiet_s)!=(excluded.free,excluded.echo,excluded.bubble,"
        "excluded.cooldown_s,excluded.max_daily,excluded.quiet_s)",
        (s, free, echo, bubble, cooldown_s, max_daily, quiet_s),
    ).rowcount:
        return
    for row in db.execute(
        "SELECT id FROM runs WHERE s=? AND state IN ('queued','running') AND request_key LIKE 'join:%'", (s,),
    ).fetchall():
        db.execute("UPDATE runs SET state='cancelled',reason='participation_changed',lease=NULL,until_ms=NULL "
                   "WHERE s=? AND id=?", (s, row["id"]))
        trace(db, s, row["id"], "run", "participation_changed", now)
    db.execute(
        "UPDATE outbox SET state='cancelled' WHERE s=? AND state IN ('pending','leased') AND run IN "
        "(SELECT run FROM participation_runs WHERE s=?)", (s, s),
    )


def usage(db, s, now):
    day, _ = window("today", now)
    result = db.execute(
        "SELECT count(*) FILTER (WHERE p.at>=?) AS used,max(p.at) AS latest FROM participation_runs p "
        "JOIN runs r ON p.s=r.s AND p.run=r.id WHERE p.s=? AND p.at>=? AND "
        "(r.state IN ('queued','running') OR EXISTS (SELECT 1 FROM outbox o WHERE o.s=r.s AND o.run=r.id "
        "AND o.state IN ('pending','leased','submitting','confirmed','uncertain')))",
        (day, s, now-86_400_000),
    ).fetchone()
    return dict(result)


def status(db, s, now):
    policy(db, s)
    row = db.execute("SELECT * FROM participation WHERE s=?", (s,)).fetchone()
    config = dict(row) if row else dict(free=0, echo=0, bubble=0, cooldown_s=180, max_daily=8, quiet_s=3600)
    config.pop("s", None)
    return {**config, **usage(db, s, now)}


def choose(db, s, msg, seq, now):
    if (msg.kind != "text" or not burst.short(msg) or msg.addressed or burst.directed_elsewhere(msg)
            or msg.at < now-60_000 or "@" in msg.text or "＠" in msg.text):
        return ""
    cfg = db.execute("SELECT * FROM participation WHERE s=? AND (free OR echo OR bubble)", (s,)).fetchone()
    if not cfg:
        return ""
    if (db.execute("SELECT 1 FROM runs WHERE s=? AND state IN ('queued','running') LIMIT 1", (s,)).fetchone()
            or db.execute("SELECT 1 FROM outbox WHERE s=? AND state IN ('pending','leased','submitting') LIMIT 1",
                          (s,)).fetchone()
            or db.execute("SELECT 1 FROM participation_runs WHERE s=? AND at>? LIMIT 1", (s, now-5000)).fetchone()):
        return ""
    counts = usage(db, s, now)
    if (counts["used"] >= cfg["max_daily"]
            or counts["latest"] is not None and now < counts["latest"] + cfg["cooldown_s"]*1000):
        return ""
    if cfg["echo"] or cfg["bubble"]:
        prev = db.execute("SELECT actor,body,at,category,request,excluded FROM events "
                          "WHERE s=? AND seq<? AND origin='live' ORDER BY seq DESC LIMIT 2", (s, seq)).fetchall()
        if (cfg["echo"] and len(prev) == 2 and len({msg.actor, *(r["actor"] for r in prev)}) == 3 and
                all(not r["request"] and not r["excluded"] and r["category"] == "text"
                    and msg.at-60_000 <= r["at"] <= msg.at and r["body"].strip() == msg.text.strip() for r in prev)):
            return "echo"
        if cfg["bubble"] and prev and msg.at-prev[0]["at"] >= cfg["quiet_s"]*1000:
            return "bubble"
    return "free" if cfg["free"] else ""
