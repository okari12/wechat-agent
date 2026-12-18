"""Calendar actions and their receipts share the caller's transaction."""
from __future__ import annotations

import json

from . import features
from .calendar import DAY, PERIODS, Rule, display, window
from .contracts import Job, Rejected, digest, encode, identifier, identity
from .delivery import enqueue
from .storage import capabilities, grant_version, policy, trace

JOB_ACTIONS = ("create", "list", "edit", "skip", "pause", "resume", "cancel")
JOB_LIMIT = 15


def _job(row):
    return Job(row["id"], row["revision"], json.loads(row["rule"]), row["text"], row["period"],
               row["format"], row["next_at"], row["state"])


def owned(db, s, actor):
    return [_job(row) for row in db.execute(
        "SELECT * FROM jobs WHERE s=? AND owner=? AND state!='cancelled' ORDER BY next_at,id",
        (s, actor))]


def _permission(db, s, actor, period, kind):
    features.require(db, s, "schedules")
    caps = capabilities(db, s, actor)
    if period:
        features.require(db, s, "group_insights")
        if kind != "group" or not {"history.read", "schedule.report"} <= caps:
            raise Rejected("report_forbidden")
    elif "schedule.repeat" not in caps:
        raise Rejected("repeat_forbidden")


def _label(job):
    title = {"this_week": "本周群报", "today": "今日群报", "previous_week": "上周群报",
             "rolling_week": "近七天群报"}.get(job.period, job.text)
    return f"{title} · {Rule.parse(job.rule).label()}"


def _describe(job):
    status = "已暂停" if job.state == "paused" else "下次 " + display(job.next_at)
    return f"{_label(job)} · {status} · 编号 {job.id[:6]}"


def _keys(data, required, optional=()):
    if not set(required) <= data.keys() <= set(required) | set(optional):
        raise Rejected("invalid_arguments")


def _find(db, s, actor, ref):
    if not isinstance(ref, str) or not ref:
        raise Rejected("ambiguous_job")
    matches = [job for job in owned(db, s, actor) if job.ref == ref]
    if len(matches) != 1:
        raise Rejected("stale_job")
    return matches[0]


def _unique(db, s, actor, job):
    for old in owned(db, s, actor):
        if (job.id != old.id and job.rule == old.rule and job.text == old.text
                and job.period == old.period and job.format == old.format):
            raise Rejected("duplicate_job")


def _create(db, s, actor, args, now, kind):
    _keys(args, ("action", "trigger"), ("text", "period", "format"))
    rule = Rule.parse(args["trigger"])
    if ("period" in args) == ("text" in args):
        raise Rejected("invalid_arguments")
    period = args.get("period", "")
    fmt = args.get("format", "text")
    text = args.get("text", "")
    if "period" in args:
        if period not in PERIODS or fmt not in ("text", "image"):
            raise Rejected("invalid_report")
    elif (fmt != "text" or not isinstance(text, str) or not 1 <= len(text.strip()) <= 200
          or any(ord(c) < 32 for c in text) or "@" in text):
        raise Rejected("invalid_reminder")
    _permission(db, s, actor, period, kind)
    count = db.execute("SELECT count(*) FROM jobs WHERE s=? AND state!='cancelled'", (s,)).fetchone()[0]
    if count >= JOB_LIMIT:
        raise Rejected("schedule_limit")
    job = Job(identity(), 1, rule.fields(), text.strip(), period, fmt, rule.next_after(now), "active")
    _unique(db, s, actor, job)
    return job


def _after(db, s, job_id, rule, after):
    candidate = rule.next_after(after)
    while db.execute("SELECT 1 FROM exceptions WHERE s=? AND job=? AND occurrence=?",
                     (s, job_id, candidate)).fetchone():
        candidate = rule.next_after(candidate)
    return candidate


def propose(db, s, actor, args, now):
    """Validate and calculate the result without mutating the schedule."""
    if not isinstance(args, dict):
        raise Rejected("invalid_arguments")
    scope = policy(db, s)
    action = args.get("action")
    place = "本群" if scope["kind"] == "group" else "本对话"
    if action == "list":
        features.require(db, s, "schedules")
        _keys(args, ("action",))
        jobs = owned(db, s, actor)
        result = "\n".join(f"{i}. {_describe(j)}" for i, j in enumerate(jobs, 1)) or "你在这里没有进行中的日程。"
        return None, None, result
    if action == "create":
        job = _create(db, s, actor, args, now, scope["kind"])
        return None, job, f"已设置，发送到{place}（北京时间）\n{_describe(job)}"
    if action not in ("edit", "skip", "pause", "resume", "cancel"):
        raise Rejected("unsupported_action")
    _keys(args, ("action", "ref", "changes") if action == "edit" else ("action", "ref"))
    old = _find(db, s, actor, args["ref"])
    if action not in ("cancel", "pause"):
        _permission(db, s, actor, old.period, scope["kind"])
    next_at, rule, state = old.next_at, old.rule, old.state
    if action == "edit":
        patch = args["changes"]
        if not isinstance(patch, dict) or not patch or patch.keys() - {"day", "weekday", "hour", "minute"}:
            raise Rejected("invalid_arguments")
        new = Rule.parse({**old.rule, **patch})
        rule, next_at = new.fields(), _after(db, s, old.id, new, now)
    elif action == "skip":
        if state != "active" or next_at <= now:
            raise Rejected("stale_job")
        next_at = _after(db, s, old.id, Rule.parse(rule), next_at)
    elif action == "resume":
        if state != "paused":
            raise Rejected("stale_job")
        state, next_at = "active", max(next_at, _after(db, s, old.id, Rule.parse(rule), now))
    else:
        state = "paused" if action == "pause" else "cancelled"
    job = Job(old.id, old.revision + 1, rule, old.text, old.period, old.format, next_at, state)
    if action == "edit":
        _unique(db, s, actor, job)
    if state == "cancelled":
        return old, job, f"已取消{place}的日程，{_label(job)}。"
    prefix = {"edit": "已改期", "skip": "已跳过下一次", "pause": "已暂停", "resume": "已恢复"}[action]
    return old, job, f"{prefix}（北京时间）\n{_describe(job)}"


def change(db, s, actor, args, now):
    old, job, answer = propose(db, s, actor, args, now)
    if not job:
        return answer
    if not old:
        db.execute("INSERT INTO jobs(s,id,owner,rule,text,period,format,next_at,state) VALUES(?,?,?,?,?,?,?,?,?)",
                   (s, job.id, actor, encode(job.rule), job.text, job.period, job.format, job.next_at, job.state))
        return answer
    if args["action"] == "skip":
        db.execute("INSERT INTO exceptions VALUES(?,?,?,?)", (s, old.id, old.next_at, job.revision))
    if db.execute("UPDATE jobs SET rule=?,next_at=?,state=?,revision=revision+1 "
                  "WHERE s=? AND id=? AND owner=? AND revision=? AND next_at=?",
                  (encode(job.rule), job.next_at, job.state, s, old.id, actor, old.revision, old.next_at)).rowcount != 1:
        raise Rejected("stale_job")
    db.execute("UPDATE runs SET state='cancelled',reason='job_changed' WHERE s=? AND job=? "
               "AND state IN ('running','queued')", (s, old.id))
    db.execute("UPDATE outbox SET state='cancelled' WHERE s=? AND state IN ('pending','leased') "
               "AND run IN (SELECT id FROM runs WHERE s=? AND job=?)", (s, s, old.id))
    return answer


def command(db, s, actor, key, args, now):
    """D3. An authenticated operator supplies a stable, per-principal operation key."""
    identifier(key)
    scope = policy(db, s)
    version = grant_version(db, s, actor)
    checksum = digest(args)
    prev = db.execute("SELECT * FROM commands WHERE s=? AND actor=? AND key=?", (s, actor, key)).fetchone()
    if prev:
        if prev["digest"] != checksum:
            raise Rejected("command_conflict")
        if prev["access"] != version or prev["policy"] != scope["policy"]:
            raise Rejected("access_changed")
        return prev["response"]
    answer = change(db, s, actor, args, now)
    db.execute("INSERT INTO commands VALUES(?,?,?,?,?,?,?,?)",
               (s, actor, key, checksum, now, scope["policy"], version, answer))
    return answer


def register_due(db, now, limit=32):
    """D4. Clock advancement, occurrence and the fixed text outbox are atomic."""
    rows = db.execute(
        "SELECT j.*,c.kind,c.policy,c.memory FROM jobs j JOIN scopes c ON c.s=j.s "
        "WHERE j.state='active' AND c.enabled=1 AND j.next_at<=? ORDER BY j.next_at LIMIT ?", (now, limit),
    ).fetchall()
    registered = 0
    for row in rows:
        s, actor = row["s"], row["owner"]
        job = _job(row)
        rule = Rule.parse(job.rule)
        try:
            _permission(db, s, actor, job.period, row["kind"])
        except Rejected:
            db.execute("UPDATE jobs SET state='paused',revision=revision+1 WHERE s=? AND id=?", (s, job.id))
            continue
        # Never replay a previously skipped future occurrence or accumulate a burst during downtime.
        occurrence = rule.latest(now)
        if occurrence < job.next_at:
            raise Rejected("invalid_occurrence")
        if db.execute("UPDATE jobs SET next_at=? WHERE s=? AND id=? AND revision=? AND next_at=?",
                      (_after(db, s, job.id, rule, now), s, job.id, job.revision, job.next_at)).rowcount != 1:
            continue
        through = db.execute("SELECT coalesce(max(seq),0) FROM events WHERE s=?", (s,)).fetchone()[0]
        run = identity()
        deadline = occurrence + (DAY if job.period else 900_000)
        if job.period == "today":
            deadline = window("today", occurrence)[0] + DAY
        elif job.period == "this_week":
            deadline = min(deadline, window("this_week", occurrence)[0] + 7 * DAY)
        state = "expired" if deadline <= now else ("queued" if job.period else "committed")
        reason = "missed_window" if state == "expired" else ""
        if db.execute("SELECT 1 FROM exceptions WHERE s=? AND job=? AND occurrence=?",
                      (s, job.id, occurrence)).fetchone():
            state, reason = "cancelled", "skipped"
        if not db.execute(
            "INSERT INTO runs(s,id,request_key,actor,job,job_rev,occurrence,anchor,through_seq,policy,"
            "memory,access,state,ready,deadline,reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(s,job,occurrence) DO NOTHING",
            (s, run, f"timer:{job.id}:{occurrence}", actor, job.id, job.revision, occurrence,
             occurrence, through, row["policy"], row["memory"], grant_version(db, s, actor), state, now, deadline, reason),
        ).rowcount:
            continue
        trace(db, s, run, "schedule", reason or state, now)
        if state == "committed":
            enqueue(db, s, run, now, f"定时提醒 · {job.text}", deadline=deadline)
        registered += 1
    return registered
