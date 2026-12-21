"""Reject unverified claims about actions and delivery in customer-visible prose."""

import re

from .egress import unquoted

_RECEIPT = re.compile(
    r"(?:^|[\n，。！!：:、, ]|我|给你|帮你|提醒|日程|任务|闹钟|偏好|原图|图片|附件|视频|语音)"
    r"(?:已经|已为你|已给你|已帮你|已|帮你|我刚|我把.{0,12})(?:经|为你|给你|帮你|把.{0,12})?"
    r"(?:设置|设好|创建|记住|保存|更新|修改|删除|取消|暂停|恢复|跳过|发(?:了|出|送|(?=[。，！!\s]|$))|发给|发到|转发|转账|提交|投递|生成[了好])"
    r"|(?:定时|提醒|日程|闹钟|偏好|原图|图片|附件|视频|语音)(?:都|也|我)?(?:已经|已)?(?:设置好|加好|设好|发出|发了|发好|保存好)"
    r"|(?:给你|替你|帮你|都|已经)(?:都)?(?:办妥|搞定)了"
    r"|(?:已经发了图|画好了|安排好|准时(?:叫|喊|提醒)你|(?:喊|叫|提醒)你|包在我身上|已经调整完毕|都搞定|一定通知你|我帮你记着了|办妥了|以后每.{1,12}我都会发)"
    r"|(?:我会|我到时|到时候我)(?:.{0,15})提醒你|(?:我|好[的呀]?[，,])记住了"
)


_DELIVERED = re.compile(
    r"(?:已(?:经)?|成功|刚刚)(?:成功|为你|给你|完成)?(?:发出|发送|送达|投递|转发|签收)|"
    r"(?:发送|投递|转发|送达)(?:已|都)?(?:成功|完成|确认)|"
    r"(?:微信|对方|收件人|设备)(?:已|已经)?(?:确认|收到|签收)|"
    r"(?:你|您|群里|大家)(?:都)?已(?:经)?(?:收到|签收)|"
    r"(?:已给你|发给你|发到群里|传给你)了"
)


_EDIT_RECEIPT = re.compile(
    r"(?:我|帮你|给你|替你|已[经]?|提醒|日程|闹钟|定时|任务).{0,16}(?:改|调整|挪)"
    r"|(?:^|[\n，,。！!])\s*(?:好[的呀啦]?\s*)?(?:改好|改完|改到|改成|改期了|调整到|挪到)"
    r"|(?:改期|调整|修改)(?:成功|完成|好了)"
)


def honest(text, request, *, has_attachments=False, recalled=False):
    answer = unquoted(text)
    # Determine forgery from the outgoing claim. An edit described by retrieved evidence can be historical.
    revised = _EDIT_RECEIPT.search(answer)
    reported = _RECEIPT.search(answer) or _DELIVERED.search(answer) or revised
    if reported and (has_attachments or not request.startswith(("翻译", "请翻译", "解释一下这句"))):
        return (
            "附件已选好，送达情况以微信回执为准。"
            if has_attachments
            else "这次没有可核实的操作回执，不能确认已经办好。"
        )
    return text


def analysis(text, request):
    """For a partial answer, drop unverified receipt sentences without losing the calculation."""
    lines = []
    for line in text.splitlines():
        pieces = [part for part in line.split("。") if honest(part, request) == part]
        if clean := "。".join(pieces).strip():
            lines.append(clean)
    return "\n".join(lines)


def require_receipt(task, request, draft):
    """Only diagnose a claimed schedule operation. This never offers or executes one."""
    from . import features, reminder_time, schedule_policy
    from .contracts import MissingCapability, Rejected
    from .storage import policy

    times = reminder_time._intervals(request)
    if not times:
        return
    if _EDIT_RECEIPT.search(draft):
        raise Rejected("schedule_unchanged")
    if not _RECEIPT.search(draft):
        return
    run = task.run
    with task.turn.store.read() as db:
        s = run["s"]
        if not features.allowed(db, s, "schedules"):
            raise MissingCapability("feature_disabled", "schedules")
        if not task.turn.native_read.actions:
            raise MissingCapability("service_unavailable", "schedules")
        when = reminder_time.verify(request, None, run["anchor"])
        schedule_policy.permit(db, s, run["actor"], "", policy(db, s)["kind"], when, "")
        schedule_policy.capacity(db, s, run["actor"])
    raise Rejected("reminder_not_created")
