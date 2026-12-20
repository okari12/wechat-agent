"""Conversation projection and the narrowly scoped activity mode of recall."""

from __future__ import annotations

import re

from .. import diagnostics
from ..contracts import Rejected, encode
from ..storage import trace
from . import lookup, projection

GUIDE = (
    "last_activity 只说明本人上次请求的处理结果。区分业务执行与每项微信回执，"
    "goals 逐项区分执行结果 result 和回执 receipt，缺项不推断。回执不等于对方已读，旧记录不能授权重做。"
)
MAX_BYTES = 768
_HISTORY = re.compile(
    r"(?:请|麻烦)?(?:帮我|给我)?(?:看看|看下|看一下|查看|查询|查一下|查查|列出|列一下|回顾|显示)?"
    r"(?:我的|我)?(?:最近|近七天|过去七天|近7天|这几天)?(?:的|我的)?(?:执行记录|任务记录|操作记录|任务执行记录)"
    r"|(?:你)?(?:最近|这几天|前几次|过去七天)(?:你)?(?:都)?(?:帮我|为我|给我)(?:做|办|执行|处理)(?:了|过)?"
    r"(?:哪些事|哪些任务|什么事|什么|啥)"
)


def previous(db, run, now):
    recent = diagnostics.previous(db, run, now)
    if not recent:
        return {}
    row, info, _, _ = recent
    result = {}
    if info["status"] != "completed":
        result["last_issue"] = diagnostics.compact(info)
    data = projection.describe(db, row, info)
    if (
        data["source"] == "对话"
        and row["reason"] == "answer"
        and not data.get("tools")
        and not data.get("goals")
        and info["status"] == "completed"
        and data["outputs"] == [{"kind": "文字", "receipt": "微信已确认"}]
    ):
        return result  # The conversation already has the ordinary text exchange.
    if len(encode(data).encode()) > MAX_BYTES:
        data["outputs"] = [{"receipt": projection.delivery_label(info["delivery"]["state"])}]
    for key in ("tools", "issues", "report", "outputs"):
        if len(encode(data).encode()) <= MAX_BYTES:
            break
        data.pop(key, None)
    if len(encode(data).encode()) > MAX_BYTES:
        # Preserve whole labels and indicate omissions rather than truncating a receipt mid-sentence.
        data["more_goals"] = True
        while data.get("goals") and len(encode(data).encode()) > MAX_BYTES:
            data["goals"].pop()
    result["last_activity"] = data
    return result


def requested(text):
    if len(text) <= 60 and _HISTORY.fullmatch(text.strip().rstrip("。？?!！")):
        return ActivityHistory()


def verified_previous(context):
    """Ground blocked claims in the previous host receipt, never in model wording."""
    shown = context.data.get("last_activity")
    if not shown or not shown.get("outputs") or shown.get("more_goals"):
        return None
    turn, run = context.turn, context.run
    with turn.store.read() as db:
        # Recheck the actual actor, scope, source and lifetime after model latency.
        current = previous(db, run, turn.clock()).get("last_activity")
    if current != shown:
        return None
    return f"上一条记录（{current['at']}）显示，{projection.explain(current)}本轮没有执行新操作。"


class ActivityHistory:
    """The subject, scope and time window come from the admitted request, never from tool arguments."""

    def invoke(self, db, run, now, args):
        if args != {"source": "activity"}:
            raise Rejected("invalid_arguments")
        lines = []
        for row in lookup.history(db, run, now):
            data = projection.describe(db, row, diagnostics.summary(db, row))
            line = f"{data['at']}  {data['source']} · " + projection.explain(data)
            if len(encode([*lines, line])) > 1800:
                break
            lines.append(line)
        return {"safe_code": "ok" if lines else "empty_result", "activity": lines}

    @staticmethod
    def on_commit(db, run, now):
        trace(db, run["s"], run["id"], "view", "activity", now)

    def render(self, observations):
        for obs in observations:
            if obs["tool"] == "recall" and "activity" in obs["result"]:
                lines = obs["result"]["activity"]
                if not lines:
                    return "近七天在这里没查到你的执行记录。"
                return "近七天在这里为你处理的最近几项（北京时间）\n" + "\n".join(lines)
        return "没有取得你的执行记录，暂时无法核实。"
