"""Local screening hook (keyword regex blocking removed to avoid false positives)."""
from __future__ import annotations

from ..persistence.runtime import check_lease
from ..persistence.storage import trace

TOPICS = ""
DENIED = "policy_denied"
UNKNOWN = "review_inconclusive"


def _local_decision(*, title="", text="", url=""):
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
