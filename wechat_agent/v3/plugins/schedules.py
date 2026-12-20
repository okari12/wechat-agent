"""The schedule plugin owns reminder examples, candidates and the commit callback."""

import re

from .. import egress, jobs, reminder_time, schedule_skip
from .. import schedule_receipts as receipts
from ..calendar import PERIODS, display, local
from ..contracts import Rejected
from ..execution.tools import schema
from ..jobs import JOB_ACTIONS
from ..reports import clean
from ..skills import Handler, Skill
from ..submission import Reply
from .material import Guide

_GUIDE = Guide(1, (
    ("schedules.md", "cb0323254ba015ee34201aad177c3ad718da832a945e37e5ec89f3442095c01b"),
    ("rules.md", "a88cf1a3a7e991f144f2bcc24c919b9872082edc0708848754bcf5938504cf9d"),
    ("native.md", "46f3c139ad0826b36bf2f23a8cc4cfc05cb12046510f652c1a51d1383e82b940"),
    ("create.md", "8874f3ae1df8469a2b173b6920b38af1b38bbc3536d1254613b2e1f7ba624714"),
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


def spec():
    string = {"type": "string", "minLength": 1, "maxLength": 200}
    clock = {"type": "integer"}
    delta = {"day": {"type": ["integer", "string"]}, "hour": clock, "minute": clock, "weekday": clock,
           "after_minutes": clock, "minutes": clock, "local": string}
    fields = {
        "op": {"enum": list(JOB_ACTIONS), "type": "string"},
        "trigger": {"type": "object", "additionalProperties": False, "required": ["kind"],
                   "properties": {"kind": {"type": "string", "enum": ["at", "daily", "weekly", "monthly", "every"]}, **delta}},
        "execution": {"type": "string", "enum": ["notice", "agent", "report"]},
        "text": string, "objective": string, "evidence": string,
        "window": {"type": "string", "enum": sorted(PERIODS)},
        "sources": {"type": "string", "enum": ["chat", "public", "both"]},
        "output": {"type": "string", "enum": ["chart", "text"]},
        "period": {"type": "string", "enum": sorted(PERIODS)},
        "format": {"type": "string", "enum": ["text", "wordcloud", "image"]},
        "target": string, "refs": {"type": "array", "items": string, "minItems": 1, "maxItems": 8},
        "changes": {"type": "object", "additionalProperties": False, "properties": delta},
        "occurrence": {"type": "string", "enum": ["pending", "next", "next_month"]},
    }
    return schema("schedule", "本人日程。仅按本人当前授权操作。notice 的 text 是原文事项，agent 的 objective 是到期只读任务，"
                  "window、sources、output 指到期取材和产物。report 用 period 和 format。北京时间，周期缺时刻为09:00。"
                  "多项各给原文 evidence。修改用已确认 refs 或原名 target，changes 只传改动字段。暂存不代表完成。",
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
    objective = data.get("objective")
    prefix = body.removesuffix(objective) if isinstance(objective, str) else body
    authority = prefix if prefix != body and reminder_time._intervals(prefix) else body
    notice = data.get("text")
    outside = body.removesuffix(notice) if isinstance(notice, str) else body
    if _WITHHELD.search(body) or _CONDITION.search(authority) or "不要" in outside:
        raise Rejected("reminder_conditional")
    supplied = data.pop("trigger", None)
    anchor = run["anchor"]
    when = reminder_time.verify(prior["body"] if prior else evidence, supplied,
                              prior["anchor"] if prior else anchor, supplement=body if prior else "", current=anchor)
    result = {"action": "create", "trigger": when}
    kind = data.pop("execution", "report" if "period" in data else "notice")
    if kind == "agent":
        if data.keys() - {"objective", "sources", "window", "output"} or "objective" not in data:
            raise Rejected("invalid_arguments")
        if "sources" in data:
            data["evidence"] = data.pop("sources")
        if (not isinstance(data["objective"], str) or data["objective"] not in evidence
                or "提醒我" in evidence or egress.redact(evidence) != evidence):
            raise Rejected("missing_authorization")
        return dict(result, task=dict(data, connection=run["read"]["connection"]))
    if kind == "report":
        if data.keys() - {"period", "format"} or "period" not in data or "提醒" in evidence:
            raise Rejected("invalid_report")
        from .reports import publication
        publication(evidence, data)
        return dict(result, **data)
    if "自动发" in evidence:
        raise Rejected("reminder_intent_unclear")
    if kind != "notice" or data.keys() - {"text"}:
        raise Rejected("invalid_arguments")
    text = data.get("text")
    if not text:
        raise Rejected("reminder_missing_text")
    if prior and prior["reason"] == "reminder_missing_text" and not (prior["quoted"] or "提醒" in body):
        raise Rejected("reminder_missing_text")
    material = prior["body"] if prior and prior["reason"] == "reminder_missing_time" else evidence
    if (not isinstance(text, str) or clean(text, 200) != text or egress.redact(text) != text
            or not material.rstrip(" 。！!").endswith(text)):
        raise Rejected("invalid_reminder")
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
    if (op not in JOB_ACTIONS or not body or egress.indirect_order(body) or egress.unquoted(body) != body
            or event.get("binding") or event.get("parts") or event.get("record")):
        raise Rejected("missing_authorization")
    if op not in ("list", "create") and (_WITHHELD.search(body) or "不要" in body or _CONDITION.search(body)):
        raise Rejected("unclear_change")
    if op == "edit" and "再取消" in body:
        raise Rejected("unclear_change")
    target = args.get("target")
    if target and (not isinstance(target, str) or "留着" in body and target in body.split("，")[-1]):
        raise Rejected("ambiguous_job")
    data = dict(args)
    data.pop("op")
    if op == "list":
        if data or event.get("reply_to"):
            raise Rejected("invalid_arguments")
        return [{"action": op}]
    if op == "create":
        prior = receipts.supplement(db, run, event, now)
        if event.get("reply_to") and not prior:
            raise Rejected("missing_authorization")
        changes = [create(run, body, data, prior)]
    else:
        if data.keys() - {"target", "refs", *({"changes"} if op == "edit" else {"occurrence"} if op == "skip" else set())}:
            raise Rejected("invalid_arguments")
        chosen = _targets(db, run, event, now, data)
        if len(chosen) > 1 and "refs" not in data:
            if op != "cancel":
                raise Rejected("ambiguous_job")
            return [{"action": "clarify", "choices": [j.ref for j in chosen]}]
        changes = []
        for job in chosen:
            command = {"action": op, "ref": job.ref}
            if op == "edit":
                command["changes"] = reminder_time.verify_change(body, job.rule["kind"], data.get("changes"), run["anchor"])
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
