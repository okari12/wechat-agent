"""Local red lines. The persona and the shared page cannot select a policy."""
from __future__ import annotations

import unicodedata
from urllib.parse import unquote

from wechat_agent.core import share_rules
from wechat_agent.core.share_review import ReviewDecision

from ..persistence.runtime import check_lease
from ..persistence.storage import trace

TOPICS = "中国政治"
DENIED = "policy_denied"
UNKNOWN = "review_inconclusive"


def _local_decision(*, title="", text="", url=""):
    # Independent checks: an adult topic must never hide a second, non-relaxable hit.
    value = unicodedata.normalize("NFKC", "\n".join((title, text, unquote(url))))
    compact = share_rules._REMOVE.sub("", value)
    if (share_rules._MINOR.search(value) or share_rules._MINOR.search(compact)) and (
        share_rules._SEXUALIZED.search(compact) or share_rules._EXPLICIT.search(value)
        or share_rules._EXPLICIT.search(compact) or share_rules._SERVICES.search(compact)
    ):
        return ReviewDecision("sexualized_minor", "text")
    if share_rules._CHINA_POLITICS.search(compact):
        return ReviewDecision("political_issue", "text")
    return None


def mark_all(app, run, entries):
    """One observation has one lease check, timestamp and commit."""
    with app.store.write() as db:
        now = app.clock()
        check_lease(db, run, now)
        for stage, code in entries:
            trace(db, run["s"], run["id"], stage, code, now)


def mark(app, run, stage, code):
    mark_all(app, run, [(stage, code)])


def verdict(app, run, decision):
    entries = []
    if decision is not None:
        entries = [("review_reason", decision.reason), ("review_category", decision.category),
                   ("review_source", decision.source)]
    action = decision.action if decision is not None else "unknown"
    if action != "allow":
        entries.append(("review", "review_denied" if action == "skip" else "review_unknown"))
    mark_all(app, run, entries)
    return {"allow": "", "skip": DENIED}.get(action, UNKNOWN)


def denies(text):
    """Pure check for material considered inside an existing transaction."""
    return _local_decision(text=text) is not None


def screen(app, run, *, title="", text="", url=""):
    block = _local_decision(title=title, text=text, url=url)
    return verdict(app, run, block) if block else ""
