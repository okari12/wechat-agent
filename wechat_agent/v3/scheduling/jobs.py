"""Calendar actions and their receipts share the caller's transaction."""
from __future__ import annotations

import json

from ..contracts import Job, Rejected, digest, encode, identifier, identity
from ..delivery.outbox import Delivery
from ..persistence.storage import grant_version, policy
from ..policy import features
from . import job_tasks, occurrences, triggers
from . import policy as schedule_policy
from . import receipts as schedule_receipts
from . import skip as schedule_skip
from .calendar import PERIODS, display

JOB_ACTIONS = ("create", "list", "edit", "skip", "pause", "resume", "cancel")


def from_row(row):
    return Job(row["id"], row["revision"], json.loads(row["rule"]), row["text"], row["period"],
               row["format"], row["next_at"], row["state"], row["focus"])


def owned(db, s, actor):
    return [from_row(row) for row in db.execute(
        "SELECT j.*,coalesce(m.focus,'') AS focus FROM open_jobs j "
        "LEFT JOIN job_modes m ON m.s=j.s AND m.job=j.id WHERE j.s=? AND j.owner=? ORDER BY j.next_at,j.id",
        (s, actor))]


def _title(job):
    title = {"this_week": "本周群报", "today": "今日群报", "previous_week": "上周群报",
             "rolling_week": "近七天群报", "yesterday": "昨日群报", "previous_month": "上月群报",
             "this_month": "本月群报"}.get(job.period, job.text)
    if job.format == "agent":
        return f"委托执行「{title}」"
    if job.format == "wordcloud":
        title = title.removesuffix("群报") + "词云"
    return title


def names(job):
    if job.text:
        return {job.text}
    if not job.period or job.focus:
        return set()
    title = _title(job)
    if job.format == "wordcloud":
        return {title}
    return {title, title + ("长图" if job.format == "image" else "文字版")}


def _label(job):
    title = _title(job)
    if job.period and job.format != "wordcloud":
        title += " · " + ("长图" if job.format == "image" else "文字版")
    if job.focus:
        title += " · " + {"tasks": "列待办", "unresolved": "未解决问题", "track": "持续跟进问题"}[job.focus]
    label = triggers.stored(job.rule).label()
    return f"{title} · {label}" if title else label


def _describe(job):
    status = "等待投递" if not job.next_at else "监听中" if job.next_at < 0 else "下次 " + display(job.next_at)
    if job.state == "paused":
        status = "已暂停"
    return f"{_label(job)} · {status} · 编号 {job.id[:6]}"


def listing(jobs, *, mismatched=()):
    return "\n".join(
        f"{i}. {_describe(j)}" + (" · " + job_tasks.BINDING_HINT if j.id in mismatched else "")
        for i, j in enumerate(jobs, 1)
    ) or "你在这里没有进行中的日程。"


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
    # A scheduled report is published to the whole room. A second subscriber would duplicate it
    # for everyone. Paused plans can coexist but must re-check the slot before resuming.
    if (job.state == "active" and job.period and not job.focus
            and job.rule["kind"] in ("daily", "weekly", "monthly")):
        existing = db.execute(
            "SELECT j.rule FROM jobs j WHERE j.s=? AND j.owner!=? AND j.state='active' "
            "AND j.period=? AND j.format=? AND NOT EXISTS "
            "(SELECT 1 FROM job_modes m WHERE m.s=j.s AND m.job=j.id)",
            (s, actor, job.period, job.format))
        if any(triggers.signature(job.rule) == triggers.signature(json.loads(row[0])) for row in existing):
            raise Rejected("duplicate_publication")


def _create(db, s, actor, args, now, kind, anchor):
    _keys(args, ("action", "trigger"), ("text", "period", "format", "focus", "task"))
    rule = triggers.requested(args["trigger"], anchor, schedule_policy.limits(db, s)["min_interval"])
    if "task" in args:
        _keys(args, ("action", "trigger", "task"))
        schedule_policy.permit(db, s, actor, "", kind, rule.fields(), "", "agent", task=args["task"])
        schedule_policy.capacity(db, s, actor)
        job = Job(identity(), 1, rule.fields(), args["task"]["objective"], "", "agent", rule.next_after(now), "active")
        _unique(db, s, actor, job)
        return job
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


def propose(db, s, actor, args, now, *, anchor=None, connection=None):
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
        result = listing(jobs, mismatched=job_tasks.mismatches(db, s, connection))
        return None, None, result
    if action == "create":
        job = _create(db, s, actor, args, now, scope["kind"], anchor)
        if job.format == "agent":
            return None, job, f"已设置定时委托，执行结果发送到{place}（北京时间）\n{_describe(job)}"
        if job.text and job.next_at > 0:
            when = triggers.stored(job.rule).label()
            answer = (f"已设置「{job.text}」提醒\n{when} 发到{place}（北京时间）\n"
                      f"下次 {display(job.next_at)}\n编号 {job.id[:6]}")
            return None, job, answer
        return None, job, f"已设置，发送到{place}（北京时间）\n{_describe(job)}"
    if action not in ("edit", "skip", "pause", "resume", "cancel"):
        raise Rejected("unsupported_action")
    _keys(args, ("action", "ref", "changes") if action == "edit" else ("action", "ref"),
          ("occurrence",) if action == "skip" else ())
    old = _find(db, s, actor, args["ref"])
    if action == "resume" and old.format == "agent" and old.id in job_tasks.mismatches(db, s, connection):
        raise Rejected("job_connection_changed")
    if old.next_at == 0 and action != "cancel":
        raise Rejected("stale_job")
    if action not in ("cancel", "pause", "edit"):
        schedule_policy.permit(db, s, actor, old.period, scope["kind"], old.rule, old.focus, old.format, job_id=old.id)
    next_at, rule, state = old.next_at, old.rule, old.state
    if action == "edit":
        new = triggers.edit(old.rule, args["changes"], anchor, schedule_policy.limits(db, s)["min_interval"])
        schedule_policy.permit(db, s, actor, old.period, scope["kind"], new.fields(), old.focus, old.format, job_id=old.id)
        rule, next_at = new.fields(), _after(db, s, old.id, new, now)
    elif action == "skip":
        if state != "active" or next_at <= now or rule["kind"] == "at":
            raise Rejected("stale_job")
        occurrence = schedule_skip.target(db, s, old, args, now)
        if occurrence == next_at:
            next_at = _after(db, s, old.id, triggers.stored(rule), next_at)
        job = Job(old.id, old.revision, rule, old.text, old.period, old.format, next_at, state, old.focus)
        return old, job, f"已跳过 {display(occurrence)} 这一次（北京时间）\n{_describe(job)}"
    elif action == "resume":
        if state != "paused":
            raise Rejected("stale_job")
        state, next_at = "active", max(next_at, _after(db, s, old.id, triggers.stored(rule), now))
    else:
        state = "paused" if action == "pause" else "cancelled"
    job = Job(old.id, old.revision + 1, rule, old.text, old.period, old.format, next_at, state, old.focus)
    if action in ("edit", "resume"):
        _unique(db, s, actor, job)
    if state == "cancelled":
        return old, job, f"已取消{place}的日程，{_label(job)}。"
    prefix = {"edit": "已改期", "pause": "已暂停", "resume": "已恢复"}[action]
    return old, job, f"{prefix}（北京时间）\n{_describe(job)}"


def change(db, s, actor, args, now, *, anchor=None, receipt_for=None, connection=None, budget=None):
    if receipt_for and isinstance(args, dict) and args.get("action") in ("resume", "list"):
        # The chat command is bound to this turn's own connection, never to model-supplied fields.
        row = db.execute("SELECT connection FROM read_runs WHERE s=? AND run=?", (s, receipt_for)).fetchone()
        connection = row[0] if row else ""
    old, job, answer = propose(db, s, actor, args, now, anchor=anchor, connection=connection)
    if not job:
        if receipt_for:
            schedule_receipts.show(db, {"s": s, "id": receipt_for}, (j.ref for j in owned(db, s, actor)))
        return answer
    _apply(db, s, actor, old, job, args, now, budget=budget)
    if old:
        schedule_receipts.retire(db, s, old.id, now, replaced=bool(receipt_for))
    if receipt_for:
        schedule_receipts.remember(db, s, receipt_for, job, answer)
    return answer


def _apply(db, s, actor, old, job, args, now, *, budget=None):
    if not old:
        db.execute("INSERT INTO jobs(s,id,owner,rule,text,period,format,next_at,state) VALUES(?,?,?,?,?,?,?,?,?)",
                   (s, job.id, actor, encode(job.rule), job.text, job.period, job.format, job.next_at, job.state))
        if job.format == "agent":
            job_tasks.bind(db, s, actor, job.id, args["task"], budget)
        if job.focus:
            db.execute("INSERT INTO job_modes VALUES(?,?,?)", (s, job.id, job.focus))
        return
    if args["action"] == "skip":
        schedule_skip.apply(db, s, actor, old, job, args.get("occurrence", old.next_at), now)
        return
    if db.execute("UPDATE jobs SET rule=?,next_at=?,state=?,revision=revision+1 "
                  "WHERE s=? AND id=? AND owner=? AND revision=? AND next_at=?",
                  (encode(job.rule), job.next_at, job.state, s, old.id, actor, old.revision, old.next_at)).rowcount != 1:
        raise Rejected("stale_job")
    db.execute("UPDATE runs SET state='cancelled',reason='job_changed' WHERE s=? AND job=? "
               "AND state IN ('running','queued')", (s, old.id))
    db.execute("UPDATE outbox SET state='cancelled' WHERE s=? AND state IN ('pending','leased') "
               "AND run IN (SELECT id FROM runs WHERE s=? AND job=?)", (s, s, old.id))


def command(db, s, actor, key, args, now, *, connection=""):
    """D3. An authenticated operator supplies a stable, per-principal operation key."""
    identifier(key)
    if isinstance(args, dict) and "task" in args:
        raise Rejected("invalid_arguments")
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
        schedule_policy.permit(db, s, actor, job.period, scope["kind"], job.rule, job.focus, job.format, job_id=job.id)
        if job.format == "agent" and job.id in job_tasks.mismatches(db, s, connection):
            raise Rejected("job_connection_changed")
        answer = occurrences.manual(db, scope, actor, job, key, now)
    else:
        answer = change(db, s, actor, args, now, connection=connection)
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
    # Settle expired submit permits before checking overlap in this same transaction.
    # A late receipt remains tied to its own attempt and cannot acknowledge a newer tick.
    for key in dict.fromkeys(row["s"] for row in rows):
        Delivery.recover(db, key, now)
    for row in rows:
        s, actor = row["s"], row["owner"]
        job = from_row(row)
        rule = triggers.stored(job.rule)
        try:
            schedule_policy.permit(db, s, actor, job.period, row["kind"], job.rule, job.focus, job.format, job_id=job.id)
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
        schedule_receipts.retire(db, s, job.id, now)
        skip = db.execute("SELECT 1 FROM exceptions WHERE s=? AND job=? AND occurrence=?",
                          (s, job.id, occurrence)).fetchone()
        key = f"timer:{job.id}:{occurrence}"
        if occurrences.queue(db, row, actor, job, now, key, occurrence, occurrence, skip=bool(skip)):
            registered += 1
    return registered
