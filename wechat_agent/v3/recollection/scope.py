"""One visible timeline for ambient context, counts, searches, aliases and source expansion."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime

from ..context.excerpts import clean
from ..contracts import Rejected
from ..knowledge import aliases, schema
from ..scheduling.calendar import CN, DAY, stamp

# The reader's own reset applies separately through Timeline.reset. A publisher's reset
# closes their older testimony even to other readers and to previously issued references.
PUBLISHED = schema.PUBLISHED.format(e="events")
_VISIBLE = (
    "s=? AND seq>? AND seq<=? AND at BETWEEN ? AND ? AND NOT excluded AND NOT request "
    "AND category='text' AND kind='text' " + PUBLISHED
)
_FIELDS = "seq,key,actor,author,body,at,reply_to,digest"


def _date(value):
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\d", value):
        try:
            return stamp(datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=CN))
        except ValueError:
            pass
    raise Rejected("invalid_arguments")


@dataclass(frozen=True)
class Timeline:
    s: str
    actor: str
    reset: int
    through: int
    start: int
    end: int
    only: str = ""

    @classmethod
    def bind(cls, db, run):
        owner = run["actor"]
        reset = db.execute(
            "SELECT through_seq FROM conversation_resets WHERE s=? AND actor=?", (run["s"], owner)
        ).fetchone()
        own = isinstance(run, dict) and run.get("only_actor")
        bound = run.get("bound_task") if isinstance(run, dict) else None
        return cls(
            run["s"],
            owner,
            reset[0] if reset else 0,
            run["through_seq"],
            bound["start"] if bound else 0,
            bound["end"] - 1 if bound else run["anchor"],
            owner if own else "",
        )

    def select(self, db, *, predicate="", params=(), limit=40, count_only=False, since=0, ascending=False):
        columns = "count(*)" if count_only else _FIELDS
        order = " ORDER BY at,seq LIMIT ?" if ascending else " ORDER BY at DESC,seq DESC LIMIT ?"
        tail = "" if count_only else order
        values = (self.s, self.reset, self.through, max(self.start, since), self.end)
        if self.only:
            predicate += " AND actor=?"
            params = (*params, self.only)
        return db.execute(
            f"SELECT {columns} FROM events WHERE " + _VISIBLE + predicate + tail,
            (*values, *params) if count_only else (*values, *params, limit),
        )

    def restrict(self, db, query):
        start = _date(query["start"]) if "start" in query else self.start
        end = _date(query["end"]) + DAY - 1 if "end" in query else self.end
        if "days" in query:
            days = query["days"]
            if type(days) is not int or not 1 <= days <= 90 or query.keys() & {"start", "end"}:
                raise Rejected("invalid_arguments", field="window")
            start = end - days * DAY
        if end < start and "end" in query:
            raise Rejected("invalid_arguments")
        view = replace(self, start=max(self.start, start), end=min(self.end, end))
        if "speaker" not in query:
            return view
        speaker = query["speaker"]
        if (
            not isinstance(speaker, str)
            or not speaker.strip()
            or speaker != clean(speaker, 36)
            or "[已隐藏]" in speaker
        ):
            raise Rejected("invalid_arguments")
        if speaker == "我":
            return replace(view, only=self.actor)
        # A name observed before or after a rename belongs to the same publisher. If reused,
        # never let the most recent speaker win merely by having sent the last message.
        rows = view._identities(db, speaker)
        if not rows and (self.start, self.end) != (view.start, view.end):
            rows = self._identities(db, speaker)
        if len(rows) > 1:
            raise Rejected("ambiguous_member")
        return replace(view, only=next(iter(rows))) if rows else None

    def _identities(self, db, speaker):
        values = (self.s, self.reset, self.through, self.start, self.end, speaker)
        extra = " AND actor=?" if self.only else ""
        actors = {
            row[0]
            for row in db.execute(
                "SELECT DISTINCT actor FROM events WHERE " + _VISIBLE + "AND author=?" + extra + " LIMIT 2",
                (*values, self.only) if self.only else values,
            )
        }
        return actors | aliases.identities(db, self, speaker)
