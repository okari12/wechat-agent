"""Collecting and deleting a quote require different capabilities."""

from ..execution.submission import Reply
from ..host.skills import Handler, Skill
from ..knowledge import quotes

QUOTES = Skill("quotes", "群金句", ("collect", "quotes", "quote_rank"))


QUOTE_MANAGEMENT = Skill("quote_management", "管理群金句", ("remove_quote",))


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
