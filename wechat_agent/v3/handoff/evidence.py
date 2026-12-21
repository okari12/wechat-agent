"""Rebuild only grounded, authorized facts and explicitly linked quotations."""

from ..contracts import Rejected, digest
from ..persistence.storage import capabilities
from ..policy import quota
from ..reporting.reports import clean
from .history import millis


def _fact(t, row, source):
    text, actor, category = row["content"], source["actor"], row["category"]
    shared = category == "group_culture"
    if (
        not text
        or text not in source["body"]
        or source["kind"] != "text"
        or clean(text, 120) != text
        or "[已隐藏]" in text
    ):
        raise Rejected("invalid_fact")
    if shared:
        if (
            t.scope.kind != "group"
            or row["subject_id"] != t.scope.peer
            or "memory.manage" not in capabilities(t.db, t.s, actor)
        ):
            raise Rejected("unverified_grant")
    elif (
        category != ("private" if t.scope.kind == "dm" else "member_trait")
        or row["subject_id"] != actor
        or t.scope.kind == "dm"
        and actor != t.scope.peer
    ):
        raise Rejected("unverified_subject")
    if t.db.execute("SELECT 1 FROM fact_evidence WHERE s=? AND source=?", (t.s, source["key"])).fetchone():
        raise Rejected("ambiguous_fact")
    subject = "" if shared else actor
    fact = digest("fact", t.s, shared, subject, text)[:32]
    if not t.db.execute("SELECT 1 FROM facts WHERE s=? AND id=?", (t.s, fact)).fetchone():
        count = t.db.execute(
            "SELECT COUNT(*) FROM facts WHERE s=? AND shared=? AND subject=?", (t.s, shared, subject)
        ).fetchone()[0]
        if count >= quota.facts(t.db, t.s, shared):
            raise Rejected("memory_full")
        t.db.execute(
            "INSERT INTO facts(s,id,revision,ref,shared,subject,member,text,created,active) "
            "VALUES(?,?,1,?,?,?,'',?,?,1)",
            (t.s, fact, fact[:10], shared, subject, text, millis(row["created_at"])),
        )
    t.db.execute("INSERT INTO fact_evidence VALUES(?,?,1,?)", (t.s, fact, source["key"]))
    return fact


def transfer(t, links):
    for row in t.source.execute("SELECT * FROM memory_items WHERE scope_id=? ORDER BY pinned DESC,id DESC", (t.old,)):
        source = t.event(row["source_event_id"])
        if not source or source["excluded"]:
            t.note("memory_items", row["id"], row, outcome="excluded" if source else "held:missing_evidence")
            continue
        try:
            fact = _fact(t, row, source)
        except Rejected as error:
            t.note("memory_items", row["id"], row, outcome="held:" + str(error))
        else:
            t.note("memory_items", row["id"], row, fact)
    for row in t.records("group_quotes"):
        number, text = row["id"], row["content"]
        source = t.event(links.get((t.old, number)))
        if (
            t.scope.kind != "group"
            or not source
            or source["excluded"]
            or source["request"]
            or source["category"] != "text"
            or source["actor"] != row["author_id"]
            or text != source["body"]
            or clean(text, 240) != text
            or t.db.execute("SELECT 1 FROM quotes WHERE s=? AND source=?", (t.s, source["key"])).fetchone()
        ):
            t.note("group_quotes", number, row, outcome="held:unverified_quote")
            continue
        t.db.execute("INSERT INTO quotes VALUES(?,?,?,'',1)", (t.s, number, source["key"]))
        t.note("group_quotes", number, row, number)
