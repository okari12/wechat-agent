"""Scope-first, snapshot-stable history and aggregate queries. All times are UTC ms."""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime

from ..contracts import Rejected
from ..knowledge import aliases
from ..media import image_notes
from ..persistence.runtime import inputs
from ..persistence.storage import capabilities, policy
from ..reporting.reports import clean, select_index
from ..scheduling.calendar import CN, DAY, PERIODS, display, local, stamp, window
from . import search
from .scope import Timeline

RANGE_KEYS = {"date", "period"}


def bounds(args, anchor, default="all"):
    if "date" in args:
        value = args["date"]
        if "period" in args or not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise Rejected("invalid_period")
        try:
            start = stamp(datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=CN))
        except ValueError:
            raise Rejected("invalid_period") from None
        if not 0 <= start <= anchor:
            raise Rejected("invalid_period")
        return start, min(start + DAY, anchor + 1)
    period = args.get("period", default)
    if period == "all":
        return 0, anchor + 1
    if period == "previous_month":
        current = local(anchor).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return stamp(local(stamp(current) - DAY).replace(day=1)), stamp(current)
    if period not in PERIODS:
        raise Rejected("invalid_period")
    return window(period, anchor)


def dates(start, end):
    if not start:
        return "全部可见记录"
    left, right = display(start)[:10], display(max(start, end - 1))[:10]
    return left if left == right else f"{left} 至 {right}"


def latest_member(db, run, name, *, timeline=None):
    """Only a unique display name may resolve to a subject. Never accept an actor ID from a model."""
    if not isinstance(name, str) or not name or clean(name, 32) != name:
        raise Rejected("unknown_member")
    if aliases.active(db,run["s"]):
        match=(timeline or Timeline.bind(db,run)).restrict(db,{"speaker":name})
        if not match or not match.only:
            raise Rejected("unknown_member")
        return match.only
    rows = db.execute(
        "SELECT DISTINCT e.actor FROM events e WHERE e.s=? AND e.author=? AND e.seq<=? "
        "AND NOT e.excluded AND e.kind NOT IN ('system','bot') AND e.at<=? AND NOT EXISTS "
        "(SELECT 1 FROM events n WHERE n.s=e.s AND n.actor=e.actor AND NOT n.excluded AND n.author!='' "
        "AND (n.at,n.seq)>(e.at,e.seq) AND n.seq<=? AND n.at<=?) LIMIT 2",
        (run["s"], name, run["through_seq"], run["anchor"], run["through_seq"], run["anchor"]),
    ).fetchall()
    if len(rows) != 1:
        raise Rejected("unknown_member")
    return rows[0][0]


def authorize(db, s, actor):
    if policy(db, s)["kind"] != "group" or "history.read" not in capabilities(db, s, actor):
        raise Rejected("report_forbidden")


def name(row):
    return clean(row["author"], 20) or "群友"


def line(row, term=""):
    value = clean(row["body"], 65_536)
    pos = value.casefold().find(term.casefold()) if term else 0
    start = max(0, pos - 30)
    snippet = ("…" if start else "") + value[start:start+130] + ("…" if start+130 < len(value) else "")
    label = dict(row).get("source_label", "")
    return f"{display(row['at'])}  {name(row)}\n{label}{snippet}"


@dataclass(frozen=True)
class Archive:
    start: int
    end: int
    where: str
    params: tuple
    request: str
    reference: str = ""
    timeline: Timeline | None = None

    @classmethod
    def open(cls, db, run, args, *, default="all"):
        s = run["s"]
        authorize(db, s, run["actor"])
        start, end = bounds(args, run["anchor"], default)
        current = None if run["job"] else inputs(db, run)[-1]
        request = current["body"] if current else ""
        reference = current["reply_to"] if current and args.get("action") == "history" else ""
        clause = ("s=? AND at>=? AND at<? AND seq<=? AND NOT excluded AND NOT request AND category!='' "
                  "AND actor!=?")
        params = (s, start, end, run["through_seq"], policy(db, s)["account"])
        timeline=None
        if aliases.active(db,s):
            timeline=replace(Timeline.bind(db,run),start=start,end=min(end-1,run["anchor"]))
            clause+=" AND seq>?"
            params+=(timeline.reset,)
        if "member" in args:
            member = latest_member(db, run, args["member"],timeline=timeline)
            if timeline:
                if not aliases.requested(db,timeline,member,args["member"],request,reference):
                    raise Rejected("unknown_member")
                timeline=replace(timeline,only=member)
            elif args["member"] not in request:
                raise Rejected("unknown_member")
            clause += " AND actor=?"
            params += (member,)
        if reference:
            clause += " AND key=?"
            params += (reference,)
        return cls(start, end, clause, params, request, reference, timeline)

    def find(self, db, terms, limit=5):
        where = self.where
        params = self.params
        if terms:
            where += " AND (" + " OR ".join("instr(lower(body),lower(?))" for _ in terms) + ")"
            params += tuple(terms)
        total = db.execute("SELECT count(*) FROM events WHERE " + where, params).fetchone()[0]
        priority = ""
        if len(terms) > 1:
            priority = "(instr(lower(body),lower(?))>0) DESC,"
            params += (terms[0],)
        rows = db.execute("SELECT * FROM events WHERE " + where +
                          " ORDER BY " + priority + "at DESC,seq DESC LIMIT ?", (*params, limit)).fetchall()
        return total, rows

    def sample(self, db, limit=24):
        # Profile evidence uses the same two-level sampling as weekly reports.
        index = db.execute("SELECT seq,actor,at,category,characters FROM events WHERE " + self.where +
                           " AND category IN ('text','shares') ORDER BY at,seq", self.params)

        def fetch(ids):
            if not ids:
                return ()
            marks = ",".join("?" for _ in ids)
            return db.execute("SELECT * FROM events WHERE " + self.where +
                              f" AND seq IN ({marks}) ORDER BY at,seq", (*self.params, *ids))

        sample = select_index(index, fetch, limit)
        return sample.total, sample.rows

    def exact(self, db, args, run):
        keyword = args.get("keyword", "")
        if ("keyword" in args and (not isinstance(keyword, str) or not keyword.strip() or len(keyword) > 64
                                  or not self.timeline and keyword not in self.request or clean(keyword) != keyword)
                or not keyword and "member" not in args and not self.reference):
            raise Rejected("invalid_keyword")
        if image_notes.allowed(db, run["s"], run["actor"]):
            total, items = image_notes.find(db, run, self, keyword)
        else:
            total, items = self.find(db, [keyword] if keyword else [])
        if not total and self.timeline and keyword and not self.reference:
            matches, more, _ = search.Retrieval().page(db,self.timeline,keyword)
            if matches:
                ids=list(matches)[:5]
                marks=",".join("?" for _ in ids)
                rows=db.execute("SELECT * FROM events WHERE "+self.where+
                                f" AND seq IN ({marks}) ORDER BY at,seq",(*self.params,*ids))
                note="，还有后续内容" if more or len(matches)>5 else ""
                return "\n\n".join([f"{dates(self.start,self.end)} · 相关片段，未逐字命中{note}",
                                     *(line(r,matches[r["seq"]]) for r in rows)])
        header = f"{dates(self.start, self.end)} · 命中 {total} 条，显示 {len(items)} 条"
        return "\n\n".join([header] + [line(row, keyword) for row in items])

    def stats(self, db):
        rows = db.execute(
            "WITH counts AS (SELECT author,count(*) OVER (PARTITION BY actor) AS n,"
            "row_number() OVER (PARTITION BY actor ORDER BY at DESC,seq DESC) AS newest,"
            "max(at) OVER (PARTITION BY actor) AS recent FROM events WHERE " + self.where + ") "
            "SELECT author,n,recent,count(*) OVER () AS people,sum(n) OVER () AS total FROM counts "
            "WHERE newest=1 ORDER BY n DESC,recent,author LIMIT 10", self.params,
        ).fetchall()
        header = dates(self.start, self.end)
        if not rows:
            return header + " · 没有可用的群聊记录。"
        title = f"{header} · {rows[0]['total']} 条 · {rows[0]['people']} 人"
        return "\n".join([title] + [f"{i}. {name(row)}  {row['n']} 条" for i, row in enumerate(rows, 1)])
