"""Daily entertainment, opt-in per scope."""

from ..contracts import Rejected, digest
from ..execution.submission import Reply
from ..host.skills import Handler, Skill
from ..scheduling.calendar import local

FORTUNE = Skill("fortune", "每日运势", ("fortune",))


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
