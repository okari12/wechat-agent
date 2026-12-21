"""Closed labels for execution facts. No user parameters, reply bodies, paths or replayable handles."""

from __future__ import annotations

import re

from .. import goal_projection
from ..calendar import display
from ..diagnostic_codes import DELIVERY_CAUSES, TOOLS, WHY
from ..report_sharing import delivery_owner

_ACTIONS = {
    "answer": "准备答复",
    "speak": "语音回复",
    "help": "查看帮助",
    "clarify": "请求澄清",
    "history": "查询聊天",
    "recall": "查询记录",
    "profile": "回顾发言",
    "stats": "群聊统计",
    "report": "生成群报",
    "render": "渲染群报",
    "wordcloud": "生成词云",
    "chart": "制作图表",
    "read_share": "读取分享",
    "inspect_share": "查看分享媒体",
    "forward_share": "准备分享媒体",
    "search": "公开搜索",
    "inspect": "看图",
    "image_history": "回查图片",
    "transcribe": "语音转写",
    "stickers": "查表情",
    "sticker": "选择表情",
    "collect": "收录金句",
    "quotes": "查金句",
    "quote_rank": "金句排行",
    "remove_quote": "删除金句",
    "fortune": "娱乐问答",
    "remember": "记录偏好",
    "record_memory": "记录记忆",
    "memories": "查询记忆",
    "forget": "遗忘",
    "pin": "记录共同决定",
    "unpin": "删除共同记录",
    "create": "新建日程",
    "list": "查看日程",
    "edit": "修改日程",
    "skip": "跳过一期",
    "pause": "暂停日程",
    "resume": "恢复日程",
    "cancel": "取消日程",
    "interject": "主动接话",
    "follow_up": "定期跟进",
    "watch": "条件通知",
}
_STATES = {
    "confirmed": "微信已确认",
    "pending": "排队中",
    "leased": "待发送",
    "submitting": "待回执",
    "failed": "发送失败",
    "uncertain": "送达未知",
    "expired": "已过期",
    "cancelled": "已取消",
}
_FORMATS = {"text": "文字", "image": "图片", "video": "视频", "voice": "语音", "forward_bundle": "合并转发"}
_ENTRY = {"join": "主动接话", "auto-share": "自动摘要", "voice": "语音", "follow": "追问"}
_STEPS = {
    "web_search": "公开搜索",
    "web_fetch": "读取链接或媒体",
    "recall": "查记录",
    "attach": "选择附件",
    "chart": "绘制图表",
    "sandbox": "沙箱计算",
    "record": "读取转发记录",
    "schedule": "日程管理",
    "memory": "记忆管理",
    "voice": "语音",
    "group_report": "生成群报",
    "create_image": "生成图片",
    "render_card": "制作卡片",
    "sticker": "选择表情",
}
_STATUS = re.compile(
    r"(?:你)?(?:刚才|刚刚|上次|刚|之前|这次|上一条|那条)?(?:你)?(?:到底)?"
    r"(?:(?:的)?(?:那条|这个|那个)?(?:(?:这|那)?(?:两|三|几|[2-9])(?:个任务|项任务|件事|项)|"
    r"(?:消息|群报|图片|图|提醒|日程|任务|回复|附件|查询|计算)(?:和(?:附件|提醒|查询|计算))?)?(?:都|分别)?"
    r"(?:成功|完成|做好|办好|设好|设上|设置好|创建|建好|执行|发|发出去|发出来|发成功|收到回执|送到|送达)了?"
    r"(?:吗|没|没有)|(?:都)?(?:做了什么|做了啥|干了什么|干了啥|执行了什么|发了什么|发了啥|做过什么|处理了什么|发的是什么))"
    r"[？?。！!]*"
)


def status_question(text):
    return len(text) <= 50 and bool(_STATUS.fullmatch(text.strip()))


def delivery_label(state):
    return {"partial": "部分发送", "none": "无投递", **_STATES}.get(state, "送达未知")


def _parts(db, s, owner):
    if not owner:
        return []
    result = []
    for kind, state, count in db.execute(
        "SELECT o.kind,o.state,(SELECT count(*) FROM presentations p WHERE p.s=o.s AND p.item=o.id) "
        "FROM outbox o WHERE o.s=? AND o.run=? ORDER BY o.part LIMIT 12",
        (s, owner),
    ):
        item = {"kind": _FORMATS.get(kind, "消息"), "receipt": _STATES.get(state, "送达未知")}
        if kind == "forward_bundle" and count:
            item["items"] = count
        result.append(item)
    return result


_AGENT_CHANGES = {
    "create": "新建定时委托",
    "edit": "修改定时委托",
    "pause": "暂停定时委托",
    "resume": "恢复定时委托",
    "skip": "跳过一期定时委托",
}


def agent_action(db, s, rid, job, reason):
    """Classify the scheduled run or its management receipt without loading the objective."""
    if job:
        if db.execute("SELECT 1 FROM jobs WHERE s=? AND id=? AND format='agent'", (s, job)).fetchone():
            return "执行定时委托"
    elif reason in _AGENT_CHANGES and db.execute(
        "SELECT 1 FROM schedule_receipts r JOIN jobs j ON j.s=r.s AND j.id=r.job "
        "WHERE r.s=? AND r.run=? AND j.format='agent'",
        (s, rid),
    ).fetchone():
        return _AGENT_CHANGES[reason]
    return ""


def _action(db, row):
    if label := agent_action(db, row["s"], row["id"], row["job"], row["reason"]):
        return label
    if (
        row["reason"] == "cancel"
        and db.execute(
            "SELECT 1 FROM run_links WHERE s=? AND child=? AND kind='cancel'", (row["s"], row["id"])
        ).fetchone()
    ):
        return "撤回本次操作"
    if row["job"] and row["state"] == "committed" and not row["reason"]:
        return "到期提醒"
    return _ACTIONS.get(row["reason"], "本次请求")


def _execution(row, issues, action):
    if row["state"] in ("queued", "running"):
        return "处理中"
    if action == "执行定时委托" and row["reason"] in ("skipped", "overlap"):
        return "已跳过"
    if row["state"] == "cancelled":
        return "已取消"
    if row["state"] == "expired":
        return "已过期"
    if row["state"] != "committed":
        return "未完成"
    if action == "执行定时委托" and row["reason"] != "answer":
        return "未完成"
    if row["job"] and not row["reason"]:
        return "已触发"
    if row["reason"] not in _ACTIONS:
        return "未完成"
    if row["reason"] == "answer":
        return "已生成答复，部分步骤未完成" if issues else "已生成答复"
    return "已执行"


def describe(db, row, info):
    s, rid = row["s"], row["id"]
    owner = delivery_owner(db, s, rid) if row["state"] == "committed" else rid
    # Classify the input only. An initial slash never grants an action or determines its result.
    shortcut = (
        row["event"]
        and db.execute(
            "SELECT 1 FROM events WHERE s=? AND key=? AND kind='text' AND trim(body) LIKE '/%'",
            (s, row["event"]),
        ).fetchone()
    )
    entry = (
        "定时任务"
        if row["job"]
        else "斜杠输入"
        if shortcut
        else _ENTRY.get(row["request_key"].partition(":")[0], "对话")
    )
    tools = list(
        dict.fromkeys(
            step["tool"] for step in info["steps"] if step["tool"] in TOOLS - {"runner", "delivery", "model"}
        )
    )
    issues = list(
        dict.fromkeys(
            step["safe_code"]
            for step in info["steps"]
            if step["tool"] != "delivery" and step["safe_code"] in WHY
        )
    )
    action = _action(db, row)
    data = {
        "at": display(row["anchor"]),
        "source": entry,
        "action": action,
        "execution": _execution(row, issues, action),
        "outputs": _parts(db, s, owner),
    }
    causes = dict.fromkeys(
        step["safe_code"]
        for step in info["steps"]
        if step["tool"] == "delivery" and step["safe_code"] in DELIVERY_CAUSES
    )
    if causes:
        data["delivery_causes"] = list(causes)
    if goals := info.get("goals"):
        data["goals"] = list(goals)
        data["execution"] = goal_projection.execution(goals)
    if tools:
        data["tools"] = tools
    if issues:
        data["issues"] = issues[:3]
    if db.execute("SELECT 1 FROM schedule_receipts WHERE s=? AND run=? AND NOT live", (s, rid)).fetchone():
        data["superseded"] = True
    if db.execute(
        "SELECT 1 FROM trace WHERE s=? AND run=? AND stage='delivery' AND code IN "
        "('image_fallback','forward_bundle_fallback','video_fallback','voice_fallback','file_fallback')",
        (s, owner),
    ).fetchone():
        data["fallback"] = "原媒体未发送，改投文字"
    if row["report_id"]:
        report = db.execute(
            "SELECT json_extract(data,'$.start'),json_extract(data,'$.end'),json_extract(data,'$.total') "
            "FROM reports WHERE s=? AND id=? AND memory=?",
            (s, row["report_id"], row["memory"]),
        ).fetchone()
        if report and all(type(n) is int for n in report):
            data["report"] = {"from": display(report[0]), "until": display(report[1]), "messages": report[2]}
    return data


def explain(data):
    action, execution = data["action"], data["execution"]
    causes = [DELIVERY_CAUSES[key] for key in data.get("delivery_causes", ())]
    if goals := data.get("goals"):
        lines = [goal_projection.explain(g, action) for g in goals]
        if action == "执行定时委托":
            lines.insert(0, "定时委托" + execution)
        lines.extend(causes)
        if data.get("superseded"):
            lines.append("日程之后有变更，以当前列表为准")
        return "。".join(lines) + "。"
    if execution == "已执行":
        initial = {
            "新建日程": "已创建提醒",
            "新建定时委托": "已创建定时委托",
            "修改日程": "已修改提醒",
            "取消日程": "已取消提醒",
            "撤回本次操作": "已停止刚才的操作，日程没有改动",
            "查看日程": "已查看提醒列表",
            "生成群报": "已生成群报",
            "生成词云": "已生成词云",
            "主动接话": "刚才是我主动接话",
        }.get(action, "已执行“" + action + "”")
    elif action == "执行定时委托":
        initial = "定时委托" + execution
    elif action == "准备答复" and execution.startswith("已生成"):
        initial = execution
    else:
        initial = action + execution
    detail = [initial]
    if action in ("准备答复", "本次请求", "执行定时委托") and (steps := data.get("tools")):
        detail.append("处理步骤包括" + "、".join(_STEPS[name] for name in steps if name in _STEPS))
    if data.get("superseded"):
        detail.append("日程之后有变更，以当前列表为准")
    if report := data.get("report"):
        detail.append(f"统计了 {report['from']} 到 {report['until']} 前的 {report['messages']} 条消息")
    detail.extend(causes)
    if "fallback" in data:
        detail.append(data["fallback"])
    for code in data.get("issues", ())[:2]:
        detail.append(WHY[code].rstrip("。"))
    for part in data["outputs"]:
        count = f"（{part['items']} 项）" if part.get("items") else ""
        label = part.get("kind", "消息") + count
        if action in ("新建日程", "新建定时委托") and label == "文字":
            label = "确认消息"
        detail.append(
            f"微信已确认发送{label}" if part["receipt"] == "微信已确认" else label + part["receipt"]
        )
    return "。".join(detail) + "。"
