"""Calendar actions and their receipts share the caller's transaction."""
from __future__ import annotations

import json

from . import features, occurrences, schedule_policy, triggers
from .calendar import PERIODS, display
from .contracts import Job, Rejected, digest, encode, identifier, identity
from .storage import grant_version, policy

JOB_ACTIONS = ("create", "list", "edit", "skip", "pause", "resume", "cancel")


def from_row(row):
    return Job(row["id"], row["revision"], json.loads(row["rule"]), row["text"], row["period"],
               row["format"], row["next_at"], row["state"], row["focus"])


def owned(db, s, actor):
    return [from_row(row) for row in db.execute(
        "SELECT j.*,coalesce(m.focus,'') AS focus FROM open_jobs j "
        "LEFT JOIN job_modes m ON m.s=j.s AND m.job=j.id WHERE j.s=? AND j.owner=? ORDER BY j.next_at,j.id",
        (s, actor))]


def _label(job):
    title = {"this_week": "本周群报", "today": "今日群报", "previous_week": "上周群报",
             "rolling_week": "近七天群报", "yesterday": "昨日群报", "previous_month": "上月群报",
             "this_month": "本月群报"}.get(job.period, job.text)
    if job.format == "wordcloud":
        title = title.removesuffix("群报") + "词云"
    if job.focus:
        title += " · " + {"tasks": "列待办", "unresolved": "未解决问题", "track": "持续跟进问题"}[job.focus]
    label = triggers.stored(job.rule).label()
    return f"{title} · {label}" if title else label


def _describe(job):
    status = "等待投递" if not job.next_at else "监听中" if job.next_at < 0 else "下次 " + display(job.next_at)
    if job.state == "paused":
        status = "已暂停"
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
        if (job.id != old.id and triggers.signature(job.rule) == triggers.signature(old.rule) and job.text == old.text
                and job.period == old.period and job.format == old.format and job.focus == old.focus):
            raise Rejected("duplicate_job")


def _create(db, s, actor, args, now, kind, anchor):
    _keys(args, ("action", "trigger"), ("text", "period", "format", "focus"))
    rule = triggers.requested(args["trigger"], anchor, schedule_policy.limits(db, s)["min_interval"])
    if rule.kind == "event":
        _keys(args, ("action", "trigger"))
        schedule_policy.permit(db, s, actor, "", kind, rule.fields(), "")
        schedule_policy.capacity(db, s, actor)
        job = Job(identity(), 1, rule.fields(), "", "", "text", -1, "active")
        _unique(db, s, actor, job)
        return job
    if ("period" in args) == ("text" in args):
        raise Rejected("invalid_arguments")
    period = args.get("period", "")
    fmt = args.get("format", "text")
    text = args.get("text", "")
    focus = args.get("focus", "")
    if "period" in args:
        if (period not in PERIODS or fmt not in ("text", "image", "wordcloud")
                or fmt == "wordcloud" and (focus or rule.kind == "condition")
                or rule.kind == "condition" and (period != "today" or focus not in ("", "tasks"))
                or focus not in ("", "tasks", "unresolved", "track")
                or focus in ("track", "unresolved") and fmt != "text"
                or focus == "track" and rule.kind == "at"):
            raise Rejected("invalid_report")
    elif ("focus" in args or fmt != "text" or not isinstance(text, str) or not 1 <= len(text.strip()) <= 200
          or any(ord(c) < 32 for c in text) or "@" in text):
        raise Rejected("invalid_reminder")
    schedule_policy.permit(db, s, actor, period, kind, rule.fields(), focus, fmt)
    schedule_policy.capacity(db, s, actor)
    job = Job(identity(), 1, rule.fields(), text.strip(), period, fmt, rule.next_after(now), "active", focus)
    _unique(db, s, actor, job)
    return job


def _after(db, s, job_id, rule, after):
    candidate = rule.next_after(after)
    while db.execute("SELECT 1 FROM exceptions WHERE s=? AND job=? AND occurrence=?",
                     (s, job_id, candidate)).fetchone():
        candidate = rule.next_after(candidate)
    return candidate


def propose(db, s, actor, args, now, *, anchor=None):
    """Validate and calculate the result without mutating the schedule."""
    if not isinstance(args, dict):
        raise Rejected("invalid_arguments")
    scope = policy(db, s)
    anchor = now if anchor is None else anchor
    action = args.get("action")
    place = "本群" if scope["kind"] == "group" else "本对话"
    if action == "list":
        features.require(db, s, "schedules")
        _keys(args, ("action",))
        jobs = owned(db, s, actor)
        result = "\n".join(f"{i}. {_describe(j)}" for i, j in enumerate(jobs, 1)) or "你在这里没有进行中的日程。"
        return None, None, result
    if action == "create":
        job = _create(db, s, actor, args, now, scope["kind"], anchor)
        if job.text and job.next_at > 0:
            when = triggers.stored(job.rule).label()
            answer = (f"已设置「{job.text}」提醒\n{when} 发到{place}（北京时间）\n"
                      f"下次 {display(job.next_at)}\n编号 {job.id[:6]}")
            return None, job, answer
        return None, job, f"已设置，发送到{place}（北京时间）\n{_describe(job)}"
    if action not in ("edit", "skip", "pause", "resume", "cancel"):
        raise Rejected("unsupported_action")
    _keys(args, ("action", "ref", "changes") if action == "edit" else ("action", "ref"))
    old = _find(db, s, actor, args["ref"])
    if old.next_at == 0 and action != "cancel":
        raise Rejected("stale_job")
    if action not in ("cancel", "pause", "edit"):
        schedule_policy.permit(db, s, actor, old.period, scope["kind"], old.rule, old.focus, old.format)
    next_at, rule, state = old.next_at, old.rule, old.state
    if action == "edit":
        new = triggers.edit(old.rule, args["changes"], anchor, schedule_policy.limits(db, s)["min_interval"])
        schedule_policy.permit(db, s, actor, old.period, scope["kind"], new.fields(), old.focus, old.format)
        rule, next_at = new.fields(), _after(db, s, old.id, new, now)
    elif action == "skip":
        if state != "active" or next_at <= now or rule["kind"] == "at":
            raise Rejected("stale_job")
        next_at = _after(db, s, old.id, triggers.stored(rule), next_at)
    elif action == "resume":
        if state != "paused":
            raise Rejected("stale_job")
        state, next_at = "active", max(next_at, _after(db, s, old.id, triggers.stored(rule), now))
    else:
        state = "paused" if action == "pause" else "cancelled"
    job = Job(old.id, old.revision + 1, rule, old.text, old.period, old.format, next_at, state, old.focus)
    if action == "edit":
        _unique(db, s, actor, job)
    if state == "cancelled":
        return old, job, f"已取消{place}的日程，{_label(job)}。"
    prefix = {"edit": "已改期", "skip": "已跳过下一次", "pause": "已暂停", "resume": "已恢复"}[action]
    return old, job, f"{prefix}（北京时间）\n{_describe(job)}"


def change(db, s, actor, args, now, *, anchor=None):
    old, job, answer = propose(db, s, actor, args, now, anchor=anchor)
    if not job:
        return answer
    if not old:
        db.execute("INSERT INTO jobs(s,id,owner,rule,text,period,format,next_at,state) VALUES(?,?,?,?,?,?,?,?,?)",
                   (s, job.id, actor, encode(job.rule), job.text, job.period, job.format, job.next_at, job.state))
        if job.focus:
            db.execute("INSERT INTO job_modes VALUES(?,?,?)", (s, job.id, job.focus))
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
    if isinstance(args, dict) and args.get("action") == "run_now":
        _keys(args, ("action", "ref"))
        job = _find(db, s, actor, args["ref"])
        if job.state != "active" or job.next_at <= 0:
            raise Rejected("stale_job")
        schedule_policy.permit(db, s, actor, job.period, scope["kind"], job.rule, job.focus, job.format)
        answer = occurrences.manual(db, scope, actor, job, key, now)
    else:
        answer = change(db, s, actor, args, now)
    db.execute("INSERT INTO commands VALUES(?,?,?,?,?,?,?,?)",
               (s, actor, key, checksum, now, scope["policy"], version, answer))
    return answer


def register_due(db, now, limit=32):
    """D4. Clock advancement, occurrence and the fixed text outbox are atomic."""
    db.execute("UPDATE jobs SET state='cancelled',revision=revision+1 WHERE next_at=-1 AND state!='cancelled' "
               "AND json_extract(rule,'$.until_ms')<=?", (now,))
    rows = db.execute(
        "SELECT j.*,c.kind,c.policy,c.memory,coalesce(m.focus,'') AS focus FROM jobs j JOIN scopes c ON c.s=j.s "
        "LEFT JOIN job_modes m ON m.s=j.s AND m.job=j.id "
        "WHERE j.state='active' AND c.enabled=1 AND j.next_at>0 AND j.next_at<=? ORDER BY j.next_at LIMIT ?", (now, limit),
    ).fetchall()
    registered = 0
    for row in rows:
        s, actor = row["s"], row["owner"]
        job = from_row(row)
        rule = triggers.stored(job.rule)
        try:
            schedule_policy.permit(db, s, actor, job.period, row["kind"], job.rule, job.focus, job.format)
        except Rejected:
            db.execute("UPDATE jobs SET state='paused',revision=revision+1 WHERE s=? AND id=?", (s, job.id))
            continue
        # Never replay a previously skipped future occurrence or accumulate a burst during downtime.
        occurrence = rule.latest(now)
        if occurrence < job.next_at:
            raise Rejected("invalid_occurrence")
        if db.execute("UPDATE jobs SET next_at=? WHERE s=? AND id=? AND revision=? AND next_at=?",
                      (0 if rule.kind == "at" else _after(db, s, job.id, rule, now),
                       s, job.id, job.revision, job.next_at)).rowcount != 1:
            continue
        skip = db.execute("SELECT 1 FROM exceptions WHERE s=? AND job=? AND occurrence=?",
                          (s, job.id, occurrence)).fetchone()
        key = f"timer:{job.id}:{occurrence}"
        if occurrences.queue(db, row, actor, job, now, key, occurrence, occurrence, skip=bool(skip)):
            registered += 1
    return registered
