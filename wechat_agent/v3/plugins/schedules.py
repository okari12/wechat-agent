"""The schedule plugin owns reminder examples, candidates and the commit callback."""

import re

from .. import egress, jobs, reminder_time, schedule_skip
from .. import schedule_receipts as receipts
from ..calendar import PERIODS, display, local
from ..contracts import Rejected
from ..execution.tools import choice, normalize, record, schema
from ..jobs import JOB_ACTIONS
from ..reports import clean
from ..skills import Handler, Skill
from ..submission import Reply
from .material import Guide

_GUIDE = Guide(1, (
    ("schedules.md", "cb0323254ba015ee34201aad177c3ad718da832a945e37e5ec89f3442095c01b"),
    ("rules.md", "a88cf1a3a7e991f144f2bcc24c919b9872082edc0708848754bcf5938504cf9d"),
    ("native.md", "46f3c139ad0826b36bf2f23a8cc4cfc05cb12046510f652c1a51d1383e82b940"),
    ("create.md", "7c1fc5542a1b5ebca20f4acfe6e451580922d24070ca21edfb3a116a6dd484ae"),
    ("list.md", "bb4bbb8b58eaeaac126bdc6fe18bde68c3fe938637472a5e86516a34b7b59f1c"),
    ("change.md", "b2fbcb86bfba9ee489d5db88f4f160da03de661268b56142659696fcd1fb3341"),
))


def material_fingerprint():
    return _GUIDE.fingerprint()


def verify_current(expected):
    if material_fingerprint() != expected:
        raise Rejected("invalid_skill")


def native_guidance(visible, action):
    if "schedules" not in visible or action not in JOB_ACTIONS:
        return ""
    return _GUIDE.load({"create": "create.md", "list": "list.md"}.get(action, "change.md"))


SCHEDULES = Skill(
    "schedules",
    "管理本人日程。创建时分开指定触发时间和执行内容。",
    JOB_ACTIONS,
    lambda: _GUIDE.load("schedules.md"),
    material_fingerprint,
)


def _schedule(db, run, args, now):
    return Reply(jobs.change(db, run["s"], run["actor"], args, now, anchor=run["anchor"],
                             receipt_for=run["id"], budget=run.get("budget") if isinstance(run, dict) else None))


def spec(db=None, run=None, grants=None):
    string = {"type": "string", "minLength": 1, "maxLength": 200}
    delta = {k: {"type": "integer", "description": label} for k, label in (
        ("hour", "北京时间 0–23 时"), ("minute", "分钟 0–59"), ("weekday", "每周一至日为 1–7"),
        ("after_minutes", "一次提醒，多少分钟后"), ("minutes", "固定间隔分钟数"))}
    delta["day"] = {"type": ["integer", "string"], "description": "每月几号或 last（月末）。"}
    delta["local"] = {**string, "description": "一次提醒的北京时间，YYYY-MM-DD HH:MM。"}
    kind = choice("一次、每天、每周、每月或固定间隔。", ("at", "daily", "weekly", "monthly", "every"))
    fields = {
        "op": choice("查本人的定时任务或提醒只传 list。创建只选一种内容。改期用 edit。", JOB_ACTIONS),
        "trigger": record("仅创建时用，原文时间明确可省略。周期未定时刻默认 09:00。", {"kind": kind, **delta}, ["kind"]),
        "text": {**string, "description": "固定提醒的原文事项，到点直接发送。"},
        "task": record("到点需要重新取证或计算的委托。", {
            "objective": {**string, "description": "用户原话中不含触发时间的任务全文。"},
            "window": choice("取材时间窗。", sorted(PERIODS)), "sources": choice("信息来源。", ["chat", "public", "both"]),
            "output": choice("交付图表或文本。", ["chart", "text"])}, ["objective"]),
        "report": record("定期本群报告。", {"period": choice("统计周期。", sorted(PERIODS)),
            "format": choice("输出形式。", ["text", "wordcloud", "image"])}, ["period"]),
        "evidence": {**string, "description": "多项创建时逐项给出含时间和事项的原话片段。"},
        "target": {**string, "description": "要变更的原名，与 refs 二选一。"},
        "refs": {"type": "array", "items": string, "minItems": 1, "maxItems": 8, "description": "本轮 confirmed_schedule_refs 中的本人日程句柄。"},
        "changes": record("仅改期时传变动字段。单次提醒改期给 local。", delta),
        "occurrence": choice("仅跳过时指定待发、下次或下月。", ["pending", "next", "next_month"]),
    }
    if grants is not None and "schedule.agent" not in grants:
        del fields["task"]
    if db is not None and not db.execute("SELECT 1 FROM open_jobs WHERE s=? AND owner=? LIMIT 1", (run["s"], run["actor"])).fetchone():
        fields["op"] = choice("list 查询本人定时任务和提醒，create 创建一项。", ("create", "list"))
        fields = {k: v for k, v in fields.items() if k not in ("target", "refs", "changes", "occurrence")}
    return schema("schedule", "管理本人提醒、定时委托和群报。返回暂存结果，以提交回执为准。",
                  fields, optional=fields.keys() - {"op"})


# A negative mandate is checked against the complete message, never just the selected span.
_WITHHELD = re.compile(
    r"算了|撤(?:回|销)(?:吧|了)?[。！!]?$|取消吧|不是(?:命令|要求)|先不|没让|等我点头|我许可|[?？]$|是什么意思|"
    r"(?:别|勿|不许|禁止|不必|不用|不需要|不要)(?:再|真的|实际)?(?:设|建|创建|安排|提醒|叫|改|执行|操作|取消)"
)
_CONDITION = re.compile(r"如果|假如|假设|除非|只有|要是|的话|查到后|才提醒|情况下|低于|高于")


def create(run, body, args, prior=None):
    """Validate a proposed job, never choose an action on behalf of the model."""
    if egress.indirect_order(body) or egress.unquoted(body) != body:
        raise Rejected("missing_authorization")
    data = dict(args)
    evidence = data.pop("evidence", body)
    if not isinstance(evidence, str) or not evidence or evidence not in body:
        raise Rejected("missing_authorization")
    # Content under an explicit future mandate may itself contain a condition.
    # A condition on *whether to schedule* may never become an unconditional write.
    task = data.get("task")
    objective = task.get("objective") if isinstance(task, dict) else None
    prefix = body.removesuffix(objective) if isinstance(objective, str) else body
    authority = prefix if prefix != body and reminder_time._intervals(prefix) else body
    notice = data.get("text")
    outside = body.removesuffix(notice) if isinstance(notice, str) else body
    if _WITHHELD.search(body) or _CONDITION.search(authority) or "不要" in outside:
        raise Rejected("reminder_conditional")
    supplied = data.pop("trigger", None)
    anchor = run["anchor"]
    try:
        when = reminder_time.verify(prior["body"] if prior else evidence, supplied,
                                  prior["anchor"] if prior else anchor, supplement=body if prior else "", current=anchor)
    except Rejected as exc:
        raise Rejected(str(exc), field="trigger") from exc
    result = {"action": "create", "trigger": when}
    if "task" in data:
        if (set(data) != {"task"} or not isinstance(task, dict) or not objective
                or task.keys() - {"objective", "sources", "window", "output"}):
            raise Rejected("invalid_arguments", field="task")
        if (not isinstance(objective, str) or objective not in evidence
                or "提醒我" in evidence or egress.redact(evidence) != evidence):
            raise Rejected("missing_authorization", field="task")
        command = dict(task, connection=run["read"]["connection"])
        if "sources" in command:
            command["evidence"] = command.pop("sources")
        return dict(result, task=command)
    if "report" in data:
        report = data["report"]
        if (set(data) != {"report"} or not isinstance(report, dict) or report.keys() - {"period", "format"}
                or "period" not in report or "提醒" in evidence):
            raise Rejected("invalid_report", field="report")
        from .reports import publication
        publication(evidence, report)
        return dict(result, **report)
    if "自动发" in evidence:
        raise Rejected("reminder_intent_unclear")
    if data.keys() - {"text"}:
        raise Rejected("invalid_arguments", field="op")
    text = data.get("text")
    if not text:
        raise Rejected("reminder_missing_text", field="text")
    if prior and prior["reason"] == "reminder_missing_text" and not (prior["quoted"] or "提醒" in body):
        raise Rejected("reminder_missing_text")
    material = prior["body"] if prior and prior["reason"] == "reminder_missing_time" else evidence
    if (not isinstance(text, str) or clean(text, 200) != text or egress.redact(text) != text
            or not material.rstrip(" 。！!").endswith(text)):
        raise Rejected("invalid_reminder", field="text")
    return dict(result, text=text)


def _targets(db, run, event, now, args):
    body = event["body"]
    s, actor = run["s"], run["actor"]
    receipts.check_version(db, run)
    owned = jobs.owned(db, s, actor)
    requested = args.get("refs")
    label = args.get("target", "")
    if not isinstance(label, str):
        raise Rejected("invalid_arguments")
    previous = receipts.options(db, run, event, now, named="提醒" in body and label in body)
    if requested is not None:
        issued = {receipts.handle(run, r): r for r in previous}
        if (label or not isinstance(requested, list) or not 1 <= len(requested) <= 8 or
                not all(isinstance(x, str) and x in issued for x in requested)
                or len(set(requested)) != len(requested)):
            raise Rejected("stale_job")
        refs = [issued[x] for x in requested]
    elif label in ("这项定时委托", "这条提醒", "这项群报"):
        timer = receipts.delivered_task(db, run, event.get("reply_to", ""), now)
        refs = [j.ref for j in owned if j.id == timer] if timer else previous
        kind = "agent" if label == "这项定时委托" else "report" if label == "这项群报" else "notice"
        if (len(refs) != 1 or "委托" in body and kind != "agent" or
                not any(j.ref in refs and ("agent" if j.format == "agent" else "report" if j.period else "notice") == kind for j in owned)):
            raise Rejected("ambiguous_job")
    elif label and label in body:
        named = [j for j in owned if {label, label.removesuffix("任务")} & jobs.names(j) and ("提醒" not in body or (j.text and j.format != "agent"))]
        if named and not event.get("reply_to"):
            return named
        refs = [j.ref for j in owned if j.ref in previous and label in receipts.labels(j, previous.index(j.ref) + 1)]
    else:
        raise Rejected("ambiguous_job")
    available = {j.ref: j for j in owned}
    if not refs or any(ref not in available for ref in refs):
        raise Rejected("stale_job")
    return [available[ref] for ref in refs]


def plan(db, run, event, now, args):
    """Resolve model-selected objects under the original issuer and the current generation."""
    body = event["body"].strip()
    op = args.get("op")
    if op not in JOB_ACTIONS:
        raise Rejected("invalid_arguments", field="op")
    if (not body or egress.indirect_order(body) or egress.unquoted(body) != body
            or event.get("binding") or event.get("parts") or event.get("record")):
        raise Rejected("missing_authorization")
    if op not in ("list", "create") and (_WITHHELD.search(body) or "不要" in body or _CONDITION.search(body)):
        raise Rejected("unclear_change")
    if op == "edit" and "再取消" in body:
        raise Rejected("unclear_change")
    target = args.get("target")
    if target and (not isinstance(target, str) or "留着" in body and target in body.split("，")[-1]):
        raise Rejected("ambiguous_job")
    data = normalize(args, spec()["function"]["parameters"])
    data.pop("op")
    for key, active in (("trigger", "create"), ("changes", "edit")):
        if op != active and reminder_time.without_padding(data.get(key), {}) == {}:
            data.pop(key)
    if op == "list":
        if data or event.get("reply_to"):
            raise Rejected("invalid_arguments", field="op")
        return [{"action": op}]
    if op == "create":
        prior = receipts.supplement(db, run, event, now)
        if event.get("reply_to") and not prior:
            raise Rejected("missing_authorization")
        changes = [create(run, body, data, prior)]
    else:
        if data.keys() - {"target", "refs", *({"changes"} if op == "edit" else {"occurrence"} if op == "skip" else set())}:
            raise Rejected("invalid_arguments", field="op")
        chosen = _targets(db, run, event, now, data)
        if len(chosen) > 1 and "refs" not in data:
            if op != "cancel":
                raise Rejected("ambiguous_job")
            return [{"action": "clarify", "choices": [j.ref for j in chosen]}]
        changes = []
        for job in chosen:
            command = {"action": op, "ref": job.ref}
            if op == "edit":
                try:
                    command["changes"] = reminder_time.verify_change(body, job.rule["kind"], data.get("changes"), run["anchor"])
                except Rejected as exc:
                    raise Rejected(str(exc), field="changes") from exc
            elif op == "skip":
                which = data.get("occurrence")
                if which == "pending":
                    waiting = schedule_skip.pending(db, run["s"], job, now)
                    if len(waiting) != 1:
                        raise Rejected("stale_job")
                    command["occurrence"] = waiting[0]["occurrence"]
                elif which in ("next", "next_month"):
                    if which == "next_month":
                        due, anchor = local(job.next_at), local(run["anchor"])
                        if 12 * (due.year - anchor.year) + due.month - anchor.month != 1:
                            raise Rejected("stale_job")
                    command["occurrence"] = job.next_at
                elif which or schedule_skip.changed_since_input(db, run, job):
                    raise Rejected("stale_job")
            changes.append(command)
    for change in changes:
        jobs.propose(db, run["s"], run["actor"], change, now, anchor=run["anchor"], connection=run["read"]["connection"])
    return changes


def validate(value, requests, material):
    """Restrict edits to refs shown this turn. jobs.change checks ownership and revision again."""
    trigger = value.get("trigger")
    if (
        value["action"] == "create"
        and isinstance(trigger, dict)
        and trigger.get("kind") == "event"
    ):
        topic = trigger.get("topic")
        if not isinstance(topic, str) or not any(
            topic in source for source in requests
        ):
            raise Rejected("invalid_topic")
    if value["action"] == "create" and "text" in value:
        body = value["text"]
        if (
            not isinstance(body, str)
            or clean(body, 200) != body
            or not any(body in source for source in requests)
        ):
            raise Rejected("invalid_reminder")
    if "ref" in value and not any(row["ref"] == value["ref"] for row in material or ()):
        raise Rejected("stale_job")


def has_jobs(db, run):
    return (
        db.execute(
            "SELECT 1 FROM open_jobs WHERE s=? AND owner=? LIMIT 1",
            (run["s"], run["actor"]),
        ).fetchone()
        is not None
    )


def candidates(db, run):
    return [
        {
            "ref": j.ref,
            "task": clean(j.text) or j.period or j.rule.get("topic"),
            "rule": j.rule,
            "focus": j.focus,
            "format": j.format,
            "next": display(j.next_at) if j.next_at > 0 else None,
            "state": j.state,
        }
        for j in jobs.owned(db, run["s"], run["actor"])
    ]


def examples(visible, grants):
    if "schedule.repeat" in grants:
        yield "每个月4号提醒发月报"
    if "group_insights" in visible and "schedule.report" in grants:
        yield "每周五晚上九点发本群周报"


def clarify(db, run, args, now):
    if isinstance(run, dict) and run.get("read") and args.get("choices"):
        refs = args["choices"]
        choices = [jobs._find(db, run["s"], run["actor"], ref) for ref in refs]
        receipts.ask(db, run, refs, now)
        return Reply(jobs.listing(choices) + "\n你想取消哪一条？")
    listing = jobs.change(db, run["s"], run["actor"], {"action": "list"}, now)
    return Reply("你想改哪一条？可以告诉我编号。\n" + listing)


SCHEDULES_HANDLER = Handler(
    SCHEDULES,
    change=_schedule,
    expand=candidates,
    validate=validate,
    more_examples=examples,
    examples=("半小时后提醒我发月报", "看看我的日程"),
)
