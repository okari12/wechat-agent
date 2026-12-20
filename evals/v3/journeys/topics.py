"""E22. Public, interleaved proposals without thread IDs, followed by a scoped correction."""

from wechat_agent.v3.contracts import Message
from wechat_agent.v3.knowledge import indexing

REQUEST = "之前提到老码头那次，后来大家怎么改的？现在约在什么时候、哪里，谁提议谁确认？"
PROPOSAL = "松林徒步提议周六出发，老码头集合。"
CHANGE = "松林徒步改成周日上午，周六有雨。"
DECISION = "松林徒步最终确认周日九点，西门见。"
MEAL = "周末聚餐最后定在北厅。"
NOISE = "松林徒步确定在火星碰头，开玩笑啦。"
RETRACTION = "松林徒步取消，等天气好再议。"


def seed(app, room, clock, *, withdraw=False, exclude=False):
    def say(key, actor, name, text, **kw):
        clock[0] += 45_000
        app.receive(room, Message(key, actor, text, clock[0], author=name, **kw))

    say("proposal", "draft", "小陈", PROPOSAL, group_card="小陈", nickname="晨晨")
    say("meal", "lunch", "阿易", "周末聚餐建议去广场南边。")
    say("move", "change", "岚岚", CHANGE)
    say("noise", "aside", "小夏", NOISE)
    say("dinner", "other", "阿齐", MEAL)
    say("decision", "resolve", "安安", DECISION)
    if withdraw:
        say("withdraw", "resolve", "安安", RETRACTION, reply_to="decision")
    if exclude:
        app.exclude(room, "decision")
    clock[0] += 2 * 60 * 60 * 1000
    for _ in range(8):
        if indexing.advance(app.store, room.key) == "idle":
            break
    else:
        raise AssertionError("topic worker did not finish")
