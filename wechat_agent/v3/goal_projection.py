"""Read committed goal labels and current packet evidence, never drafts or packet bodies."""

from __future__ import annotations

import json

from .activity import lookup
from .diagnostic_codes import WHY, code
from .report_sharing import delivery_owner

_NAMES = {
    "answer": "回答",
    "reading": "查阅",
    "schedule": "提醒",
    "attachment": "附件",
    "computation": "计算",
}
_RESULTS = {"completed": "已完成", "partial": "部分完成", "failed": "未完成", "needs_input": "未执行，待补充"}
_STATES = {
    "confirmed": "微信已确认",
    "failed": "发送失败",
    "pending": "排队中",
    "leased": "待发送",
    "submitting": "已提交，等待回执",
    "uncertain": "送达未知",
    "expired": "已过期",
    "cancelled": "已取消",
}


def _receipt(goal, packets):
    states = []
    for ref in json.loads(goal["parts"]):
        if (
            type(ref) is not dict
            or ref.keys() - {"part", "position"}
            or type(ref.get("part")) is not int
            or ref["part"] < 0
            or "position" in ref
            and (type(ref["position"]) is not int or ref["position"] < 1)
        ):
            return "送达未知"
        packet = packets.get(ref["part"])
        if not packet:
            states.append("送达未知")
            continue
        kind, state, positions = packet
        label = _STATES.get(state, "送达未知")
        if kind == "forward_bundle":
            linked = ref.get("position") in positions
            label = "合并包" + label + ("，原件无独立回执" if linked else "，无单项凭据")
        elif kind == "text" and goal["kind"] == "attachment":
            label = (
                "原件未发送，微信已确认替代文字" if state == "confirmed" else "原件未发送，替代文字" + label
            )
        elif "position" in ref and ref["position"] not in positions:
            label = "送达未知"
        states.append(label)
    distinct = list(dict.fromkeys(states))
    if len(distinct) > 1:
        return "分项回执不同（" + "、".join(distinct) + "）"
    return distinct[0] if distinct else ""


def read(db, row):
    if row["state"] != "committed":
        return []
    s, rid = row["s"], row["id"]
    goals = db.execute(
        "SELECT g.kind,g.result,g.safe_code,g.parts FROM goal_results g JOIN runs r "
        "ON r.s=g.s AND r.id=g.run AND r.revision=g.revision "
        "WHERE g.s=? AND g.run=? AND g.revision=? AND r.actor=? AND r.state='committed' "
        "ORDER BY g.ordinal",
        (s, rid, row["revision"], row["actor"]),
    ).fetchall()
    if not goals or not lookup.visible(db, row, None):
        return []
    packets = {}
    for part, kind, state, position in db.execute(
        "SELECT o.part,o.kind,o.state,p.position FROM outbox o LEFT JOIN presentations p "
        "ON p.s=o.s AND p.item=o.id WHERE o.s=? AND o.run=?",
        (s, delivery_owner(db, s, rid)),
    ):
        positions = packets.setdefault(part, (kind, state, set()))[2]
        if position is not None:
            positions.add(position)
    return [
        {
            "kind": goal["kind"],
            "result": goal["result"],
            "safe_code": code(goal["safe_code"]),
            "receipt": _receipt(goal, packets),
        }
        for goal in goals
        if goal["kind"] in _NAMES and goal["result"] in _RESULTS
    ]


def execution(goals):
    results = {g["result"] for g in goals}
    if results == {"completed"}:
        return "已完成"
    if results & {"completed", "partial"}:
        return "部分完成"
    return "未执行，待补充" if results == {"needs_input"} else "未完成"


def explain(goal, action):
    kind, result = goal["kind"], goal["result"]
    name = "定时委托" if kind == "schedule" and action.endswith("定时委托") else _NAMES[kind]
    message = name + _RESULTS[result]
    if kind == "schedule" and (action in ("新建日程", "新建定时委托") or result != "completed"):
        message = {
            "completed": f"已创建{name}",
            "failed": f"{name}未创建",
            "needs_input": f"{name}未创建，待补充",
        }.get(result, message)
    elif kind == "answer" and result == "completed":
        message = "回答已生成"
    elif kind == "attachment" and result == "completed":
        message = "附件已准备"
    if goal["safe_code"] == "result_unknown":
        message = name + "结果尚未确认"
    if result != "completed" and (why := WHY.get(goal["safe_code"])):
        message += "，" + why.rstrip("。")
    if receipt := goal["receipt"]:
        if kind == "schedule":
            receipt = ("确认消息" if result == "completed" else "说明消息") + receipt
        message += "，" + receipt
    return message
