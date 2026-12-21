"""Capture direct inputs before enriching them with quotes, linked records or tool output."""

from __future__ import annotations

from dataclasses import dataclass

from ..contracts import Rejected, digest
from ..execution.tools import State
from ..intake import revision
from ..persistence.runtime import inputs


@dataclass(frozen=True)
class Span:
    event: str
    revision: int
    purpose: str
    start: int
    end: int


@dataclass(frozen=True)
class RequestView:
    spans: tuple[Span, ...]
    bound: bool
    continuing: bool
    fingerprint: str

    def tracking(self):
        def check(previous):
            if previous != {"binding": self.fingerprint}:
                raise Rejected("missing_authorization")

        return State("request_v1", lambda: {"binding": self.fingerprint}, check)


def capture(db, run):
    """Raw spans are local to their source event. Only a digest survives a handoff."""
    raw = inputs(db, run)
    events = revision.tracked_inputs(raw)
    current = events[-1]
    if len(current["body"]) > 6000:
        raise Rejected("input_budget")
    prefix = run["request_key"].partition(":")[0]
    continuing = prefix == "follow"
    bound = bool(events[0].get("binding") or current.get("binding"))
    spans = []
    if raw[0].get("binding"):
        source = db.execute(
            "SELECT b.source,b.kind,length(e.body) AS size,length(m.body) AS mention "
            "FROM bound_inputs b JOIN events e ON e.s=b.s AND e.key=b.source "
            "JOIN events m ON m.s=b.s AND m.key=? WHERE b.s=? AND b.run=?",
            (run["event"], run["s"], run["id"]),
        ).fetchone()
        if not source:
            raise Rejected("missing_authorization")
        spans.append(Span(source["source"], 1, "bound_" + source["kind"], 0, source["size"]))
        spans.append(Span(run["event"], 1, "mention", 0, source["mention"]))

    for index, event in enumerate(raw, 1):
        if index != event["revision"]:
            raise Rejected("access_changed")
        purpose = (
            "amendment" if index > 1 else {"voice": "transcript", "follow": "follow"}.get(prefix, "direct")
        )
        if event.get("binding"):
            continue
        if event.get("reply_to"):
            # A reference identifies material. It contributes no instruction text.
            spans.append(Span(event["reply_to"], index, "reference", 0, 0))
        for key, body in event.get("parts") or [(event["key"], event["body"])]:
            spans.append(Span(key, index, purpose if key == event["key"] else "fragment", 0, len(body)))

    fingerprint = digest(
        "request-v1",
        run["s"],
        run["actor"],
        run["id"],
        run["anchor"],
        prefix,
        [vars(span) for span in spans],
        [e["body"] for e in raw],
        current["body"],
        current.get("binding"),
    )
    return events, RequestView(tuple(spans), bound, continuing, fingerprint)
