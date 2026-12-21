"""Reject unverified claims about actions and delivery in customer-visible prose."""

import re

from .egress import unquoted

_RECEIPT = re.compile(
    r"(?:^|[\n，。！!：:、, ]|我|给你|帮你|提醒|日程|任务|闹钟|偏好|记忆|原图|图片|附件|视频|语音)"
    r"(?:已经|已为你|已给你|已帮你|已|帮你|我刚|我把.{0,12})(?:经|为你|给你|帮你|把.{0,12})?"
    r"(?:设置|设好|设定|创建|保存|更新|删除|删掉|取消|暂停|恢复|跳过|发(?:了|出|送|(?=[。，！!\s]|$))|发给|发到|转发|转账|提交|投递|生成[了好])"
    r"|(?:定时|提醒|日程|闹钟|偏好|原图|图片|附件|视频|语音)(?:都|也|我)?(?:已经|已)?(?:设置好|加好|设好|发出|发了|发好|保存好|取消了|删除了)"
    r"|(?:给你|替你|帮你|都|已经)(?:都)?(?:办妥|搞定)了"
    r"|(?:已经发了图|画好了|安排好|准时(?:叫|喊|提醒)你|(?:喊|叫|提醒)你|包在我身上|都搞定|一定通知你|我帮你记着了|办妥了|以后每.{1,12}我都会发)"
    r"|(?:我会|我到时|到时候我)(?:.{0,15})提醒你"
    r"|已(?:经)?(?:帮你|给你)?(?:永久|长期)?(?:记下|记住|存入|写入|存好|记录到)"
    r"|(?:记忆|偏好)(?:里|中)?(?:已经|已|都)?(?:保存|存好|记下|写入|更新|清除|删除|忘掉)(?:成功|了|好|完成)"
    r"|(?:存入|保存到|写入|加入)(?:了)?(?:你的|我的)?(?:长期|永久)?记忆"
    r"|(?:设好|设置好|取消|删除)了(?:你的|这个|这条)?(?:提醒|日程|闹钟|定时任务)"
    r"|(?:我|已)(?:给你|帮你|替你)?设好(?:了)?(?:提醒|日程|闹钟|定时任务)"
    r"|(?:提醒|日程|闹钟|定时任务)(?:设置|取消|删除|改期)(?:成功|完成)"
)


_DELIVERED = re.compile(
    r"(?:已(?:经)?|成功|刚刚)(?:成功|为你|给你|完成)?(?:发出|发送|送达|投递|转发|签收)|"
    r"(?:发送|投递|转发|送达|签收)(?:已|都)?(?:成功|完成|确认)|"
    r"(?:微信|对方|收件人|设备)(?:已|已经)?(?:确认|收到|签收|送达)|"
    r"(?:你|您|群里|大家)(?:都)?已(?:经)?(?:收到|签收)|"
    r"(?:已给你|发给你|发到群里|传给你|发出来|送达|签收)了"
)


# A new time or a claimed reschedule is concrete even if the request never mentioned a calendar.
_EDIT_RECEIPT = re.compile(
    r"(?:已经调整完毕|已(?:经)?(?:帮你|给你)?改期|改期(?:成功|完成|好了|了))"
    r"|(?:^|[\n，,。！!]|我|帮你|给你|替你|已(?:经)?|提醒|日程|闹钟|定时|任务|时间)\s*"
    r"(?:改|调整|挪|延)(?:到|至|成)(?:了)?(?:周|星期|明|后天|下周|今天|早上|上午|下午|晚上|\d+[:：点时号日月])"
)
# An acknowledgement alone ("改好了", "记住了") doesn't establish a persistent change.
_ACK = re.compile(
    r"改(?:好|完|到|成|了|至|为)|调整(?:好|到|完|了)|挪到|已(?:经)?修改|修改(?:好|完|成功)"
    r"|设(?:置)?好了|删了|取消了|已(?:经)?将.{1,20}(?:取消|删除)|记住[了啦]|记下了"
)
_OBJECT = re.compile(r"提醒|日程|闹钟|定时|待办|改期|改到每|改到明|记忆|偏好|帮我记|请记住|^记住(?![了啦])")


def _claim(answer, request):
    if _DELIVERED.search(answer) or _RECEIPT.search(answer) or _EDIT_RECEIPT.search(answer):
        return True
    # An edit acknowledgement can introduce copy that itself mentions a reminder.
    ack = _ACK.search(answer)
    if not ack:
        return False
    if _OBJECT.search(unquoted(request).partition("：")[0]):
        return True
    lead, _, body = answer.partition("：")
    return bool(_OBJECT.search(lead) or (_ACK.search(body) and _OBJECT.search(body)))


# A missing image cannot support a positive account of its contents.
_VISUAL_ASSERTION = re.compile(r"(?:图[片像]?|照片|截图)(?:里|上|中|内)(?:面)?(?:有|画|写|显示|可见|是|出现)|(?:张图[片像]?|照片|截图)(?:是|显示|拍到)")


def visual_claim(text):
    return _VISUAL_ASSERTION.search(unquoted(text)) or _DELIVERED.search(unquoted(text))


def analysis(text, request, *, unseen=False):
    """Remove suspect sentences. Mask quoted punctuation but slice the unmodified original."""
    masked = unquoted(text)
    kept = (text[m.start():m.end()] for m in re.finditer(r"[^。！？!?；;\n]*[。！？!?；;\n]+|[^。！？!?；;\n]+$", masked)
            if not _claim(m[0], request) and not (unseen and _VISUAL_ASSERTION.search(m[0])))
    return "".join(kept).strip()


def honest(text, request, *, has_attachments=False, recalled=False):
    answer = unquoted(text)
    if not _claim(answer, request):
        return text
    if has_attachments:
        body = analysis(text, request)
        if body and not _claim(unquoted(body), request):
            return body
        return "附件已选好，送达情况以微信回执为准。"
    return "这次没有可核实的操作回执，不能确认已经办好。"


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
