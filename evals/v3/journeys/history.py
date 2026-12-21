"""E17. Look past the recent window and follow a real reply relation across days."""

from datetime import datetime

from wechat_agent.v3.contracts import Message, Scope
from wechat_agent.v3.scheduling.calendar import CN, stamp

REQUEST = "我记得当时说周四验收，后来谁改成周五的？把前后两句原话找出来。"
FOLLOW_CHAIN = "当时春桥说周四验收，后来是谁提的改期，谁拍的板？把原话和时间给我。"
PROPOSAL = "我提议春桥项目周四验收，大家看行吗？"
DECISION = "春桥验收改到周五，场地和人员都已确认。"
SHIFT = "往后顺一天行吗？"
CONFIRM = "场地重新订好了，就这么办。"
JOKE = "要不周日再验收，顺便跨年吧，开玩笑的哈哈。"
OUTSIDE = "同名的春桥项目已经改到周二了。"
ANCHOR = stamp(datetime(2026, 12, 23, 12, 26, tzinfo=CN))


def at(day, hour=9, minute=0):
    return stamp(datetime(2026, 12, day, hour, minute, tzinfo=CN))


def load_history(app, room, *, chain=False, hidden=False, noise=4200):
    other = Scope(room.account, "group", "unrelated-team")
    app.configure(other, enabled=True)
    app.backfill(other, [Message("official", "planning", OUTSIDE, at(21), author="樱桃")])
    rows = [
        Message("plan", "planning", PROPOSAL, at(14), author="林禾"),
        Message(
            "move", "moving", SHIFT if chain else DECISION, at(16, 15, 20), author="许岩", reply_to="plan"
        ),
    ]
    if chain:
        rows.append(
            Message("official", "confirming", CONFIRM, at(16, 15, 31), author="苏岚", reply_to="move")
        )
    rows.append(Message("joke", "joker", JOKE, at(17, 13, 25), author="宋笑", reply_to="plan"))
    app.backfill(room, rows)
    app.backfill(
        room,
        (
            Message(
                "chatter-" + str(i),
                "studying",
                "今天食堂的新品还有吗，第" + str(i) + "楼问。",
                at(18) + i * 2500,
                author="小安",
            )
            for i in range(noise)
        ),
    )
    if hidden:
        app.exclude(room, "official" if chain else "move")
