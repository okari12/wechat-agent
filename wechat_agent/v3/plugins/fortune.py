"""Daily entertainment, opt-in per scope."""

from ..calendar import local
from ..contracts import Rejected, digest
from ..skills import Handler, Skill
from ..submission import Reply

FORTUNE = Skill(
    "fortune",
    "当天个人运势，仅供娱乐。",
    ("fortune",),
    '仅供娱乐的今日运势，用 {"action":"fortune"}，同一人当天重复询问的结果一致。'
    "不可用于真实预测，不填写他人身份或其它参数。",
)


def _fortune(db, run, args, now):
    if set(args) != {"action"}:
        raise Rejected("invalid_arguments")
    day = local(run["anchor"]).date().isoformat()
    value = int(digest(day, run["s"], run["actor"])[:12], 16)
    suggestions = (
        "散步时留意一棵没见过的树",
        "和老朋友聊两句",
        "给自己留十分钟听歌",
        "给喜欢的书折一张书签",
        "把想做的小事提前一点",
        "换条路看看今天的街景",
    )
    return Reply(
        f"{day} 今日好运值 {value % 100 + 1} / 100。{suggestions[(value // 100) % len(suggestions)]}。仅供娱乐。"
    )


FORTUNE_HANDLER = Handler(FORTUNE, change=_fortune, examples=("今天运气怎么样",))
