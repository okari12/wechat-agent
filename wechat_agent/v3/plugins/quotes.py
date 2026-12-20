"""Collecting and deleting a quote require different capabilities."""

from .. import quotes
from ..skills import Handler, Skill
from ..submission import Reply

QUOTES = Skill(
    "quotes",
    "收藏原话、找群金句或查看贡献榜。",
    ("collect", "quotes", "quote_rank"),
    '收藏引用或上一条原话用 {"action":"collect"}，自定义文案才额外给 text。'
    '找金句用 {"action":"quotes","keyword":"关键词"}，关键词可省略。贡献榜用 {"action":"quote_rank"}。'
    "引用对象由系统定位，不猜作者或来源。自定义文案必须逐字摘自本次委托。",
)


QUOTE_MANAGEMENT = Skill(
    "quote_management",
    "按明确的编号删除群金句。",
    ("remove_quote",),
    '按明确编号删除本群金句用 {"action":"remove_quote","number":12}。'
    "没有明确数字编号时先澄清。",
)


def _quotes(db, run, args, now):
    return Reply(
        quotes.handle(db, run, args, now), derived=args["action"] != "remove_quote"
    )


QUOTES_HANDLER = Handler(
    QUOTES,
    change=_quotes,
    requires=("history.read",),
    group_only=True,
    examples=("翻一句关于周会的金句",),
)


QUOTE_MANAGEMENT_HANDLER = Handler(
    QUOTE_MANAGEMENT,
    change=_quotes,
    requires=("history.read", "quotes.manage"),
    group_only=True,
    enabled_with=("quotes",),
)
