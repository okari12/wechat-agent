"""The schedule plugin owns reminder examples, candidates and the commit callback."""

import re

from ..contracts import MAX_SHARE_IMAGES, Rejected
from ..execution.submission import Reply
from ..execution.tools import choice, normalize, record, schema
from ..host.skills import Handler, Skill
from ..policy import egress
from ..reporting.reports import clean
from ..scheduling import job_tasks, jobs, receipts, reminder_time
from ..scheduling import skip as schedule_skip
from ..scheduling.calendar import PERIODS, local
from ..scheduling.jobs import JOB_ACTIONS
from .material import Guide

_GUIDE = Guide(1, (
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


SCHEDULES = Skill("schedules", "本人日程", JOB_ACTIONS)


def _schedule(db, run, args, now):
    return Reply(jobs.change(db, run["s"], run["actor"], args, now, anchor=run["anchor"],
                             receipt_for=run["id"], budget=run.get("budget") if isinstance(run, dict) else None))


def _delegation(db, run, string, media):
    if db is None:
        names = {"archive", "shares", "search"}
        outputs = {"text": 1, "image": MAX_SHARE_IMAGES, "video": 1, "chart": 1}
    else:
        names, _, outputs = job_tasks.available(db, run["s"], run["actor"])
    fields = {
        "objective": {**string, "description": "用户原话中不含触发时间的任务全文，保留交付要求。"},
        "output": choice("必交付的结果。发视频选 video，发照片选 image，画图表选 chart，只有文字任务才选 text。缺权限不可降成文字任务。",
                         [k for k in outputs if media or k not in ("image", "video")]),
    }
    if "archive" in names:
        fields["window"] = choice("取材时间窗。", sorted(PERIODS))
    if sources := job_tasks.evidence_options(names):
        fields["sources"] = choice("信息来源。", sources)
    if media and "image" in outputs:
        fields["count"] = {"type": "integer", "minimum": 1, "maximum": outputs["image"], "description": "需交付的不同图片张数，默认一张。"}
    return record("到点重新取证或计算，结果发回本群。", fields, ["objective", "output"])


def spec(db=None, run=None, grants=None, *, media=True):
    string = {"type": "string", "minLength": 1, "maxLength": 200}
    delta = {k: {"type": "integer", "description": label} for k, label in (
        ("hour", "北京时间 0–23 时"), ("minute", "分钟 0–59"), ("weekday", "每周一至日为 1–7"),
        ("after_minutes", "一次提醒，多少分钟后"), ("minutes", "固定间隔分钟数"))}
    delta["day"] = {"type": ["integer", "string"], "description": "每月几号或 last（月末）。"}
    delta["local"] = {**string, "description": "一次提醒的北京时间，YYYY-MM-DD HH:MM。"}
    kind = choice("一次、每天、每周、每月或固定间隔。", ("at", "daily", "weekly", "monthly", "every"))
    fields = {
        "op": choice("查本人的定时任务或提醒只传 list。创建只选一种内容。改期用 edit。", JOB_ACTIONS),
        "trigger": record("创建时按请求填写北京时间。周期缺时刻默认 09:00；时间不明先问。", {"kind": kind, **delta}, ["kind"]),
        "text": {**string, "description": "固定提醒，截取本人原话中的事项，到点直接发送，保留书名与必要标点。"},
        "report": record("定期本群报告。", {"period": choice("统计周期。", sorted(PERIODS)),
            "format": choice("输出形式。", ["text", "wordcloud", "image"])}, ["period"]),
        "evidence": {**string, "description": "多项创建时，分别给出本人本次的原话证据。"},
        "target": {**string, "description": "要变更的原名，与 refs 二选一。"},
        "refs": {"type": "array", "items": string, "minItems": 1, "maxItems": 8, "description": "本轮 confirmed_schedule_refs 中的本人日程句柄。"},
        "changes": record("仅改期时传变动字段。单次提醒改期给 local。", delta),
        "occurrence": choice("仅跳过时指定待发、下次或下月。", ["pending", "next", "next_month"]),
    }
    if grants is None or "schedule.agent" in grants:
        fields["task"] = _delegation(db, run, string, media)
    if db is not None and not db.execute("SELECT 1 FROM open_jobs WHERE s=? AND owner=? LIMIT 1", (run["s"], run["actor"])).fetchone():
        fields["op"] = choice("list 查询本人定时任务和提醒，create 创建一项。", ("create", "list"))
        fields = {k: v for k, v in fields.items() if k not in ("target", "refs", "changes", "occurrence")}
    return schema("schedule", "管理本人提醒、定时委托和群报。返回暂存结果，以提交回执为准。",
                  fields, optional=fields.keys() - {"op"})


# Only refusals and unresolved prerequisites constrain an action. They may not be
# dropped by passing a shorter evidence span. A future task's *content* can be conditional.
_VETO = re.compile(
    r"(?:不(?:要|用|许|必|需要)|禁止|先不|别|勿)(?:再|真的?|实际|帮我|把[^,。]{1,24}|每[^,。]{0,20})?(?:设|建|创建|安排|提醒|叫|改|执行|操作|取消)"
    r"|(?:^|[,。;])(?:先)?(?:算了(?:取消)?|撤回|撤销|取消)(?:吧|了)?$|没让|不是命令|等我点头|我许可"
    r"|(?:^|[,。;])(?:如果|假如|假设|除非|只有|要是)|(?:的话|情况下|查到后|[高低]于\d+元)[,。;]|才提醒"
)


def _authority(body, subject=None):
    command = egress.authored(body)
    if not command:
        raise Rejected("missing_authorization")
    if isinstance(subject, str) and body.endswith(subject) and subject != body:
        command = egress.authored(body[:-len(subject)])
    if _VETO.search(command):
        raise Rejected("reminder_conditional")


def create(run, body, args, prior=None):
    """Validate one typed job. Parsing natural language is only a fallback for omitted triggers."""
    data = dict(args)
    evidence = data.pop("evidence", body)
    if not isinstance(evidence, str) or not evidence or evidence not in body or not egress.authored(evidence):
        raise Rejected("missing_authorization")
    task = data.get("task")
    objective = task.get("objective") if isinstance(task, dict) else None
    pos = body.index(evidence)
    if not egress.unquoted(body)[pos:pos + len(evidence)].strip("□ "):
        raise Rejected("missing_authorization")
    _authority(body, objective)
    if ("task" in data or "report" in data) and "提醒我" in egress.authored(body):
        raise Rejected("missing_authorization")
    supplied = data.pop("trigger", None)
    anchor = run["anchor"]
    try:
        if prior:
            when = reminder_time.verify(prior["body"], supplied, prior["anchor"], supplement=body, current=anchor)
        elif supplied is not None:
            when = reminder_time.typed(supplied, anchor, evidence)
        else:
            when = reminder_time.verify(evidence, None, anchor)
    except Rejected as exc:
        raise Rejected(str(exc), field="trigger") from exc
    result = {"action": "create", "trigger": when}
    if "task" in data:
        if (set(data) != {"task"} or not isinstance(task, dict) or not objective
                or task.keys() - {"objective", "sources", "window", "output", "count"}):
            raise Rejected("invalid_arguments", field="task")
        if (not isinstance(objective, str) or objective not in evidence or evidence == objective
                or egress.redact(evidence) != evidence):
            raise Rejected("missing_authorization", field="task")
        command = dict(task, connection=run["read"]["connection"])
        if "sources" in command:
            command["evidence"] = command.pop("sources")
        return dict(result, task=command)
    if "report" in data:
        report = data["report"]
        if (set(data) != {"report"} or not isinstance(report, dict) or report.keys() - {"period", "format"}
                or "period" not in report):
            raise Rejected("invalid_report", field="report")
        from .reports import publication
        publication(evidence, report)
        return dict(result, **report)
    if data.keys() - {"text"}:
        raise Rejected("invalid_arguments", field="op")
    text = data.get("text")
    if not text:
        raise Rejected("reminder_missing_text", field="text")
    if (not isinstance(text, str) or clean(text, 200) != text or egress.redact(text) != text
            or "[已隐藏]" in text):
        raise Rejected("invalid_reminder", field="text")
    # A follow-up may only reuse the subject of a confirmed, unexpired question.
    material = prior["body"] if prior and prior["reason"] == "reminder_missing_time" else evidence
    if prior and prior["reason"] == "reminder_missing_text" and not prior["quoted"] and text == body:
        raise Rejected("reminder_missing_text")
    if text not in material or text.startswith(("，", ",")):
        raise Rejected("invalid_reminder", field="text")
    # A second calendar in the proposed message must not be folded into one fixed notice.
    if any(reminder_time.split_leading(t)[0] for t in egress.public_text(text).split(",")[1:]):
        raise Rejected("invalid_reminder", field="text")
    if not prior and (text == evidence or material.partition(text)[0].endswith(("不要", "别", "不许"))):
        raise Rejected("missing_authorization", field="text")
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
    if (not egress.authored(body) or event.get("binding") or event.get("parts") or event.get("record")):
        raise Rejected("missing_authorization")
    if op not in ("list", "create"):
        _authority(body)
    if op == "edit" and "再取消" in body:
        raise Rejected("unclear_change")
    if op == "cancel" and isinstance(args.get("target"), str) and "留着" in body and args["target"] in body.split("，")[-1]:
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
        if event.get("reply_to") and not prior and (set(data) & {"task", "report"}
                or not isinstance(data.get("text"), str) or data["text"] not in body):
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
                changeset = data.get("changes")
                if not isinstance(changeset, dict) or not changeset:
                    raise Rejected("invalid_arguments", field="changes")
                command["changes"] = reminder_time.fields_for(job.rule["kind"], changeset)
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
    more_examples=examples,
    examples=("半小时后提醒我发月报", "看看我的日程"),
)
