"""Write safe, revision-bound completion labels based on the actual outbox in Runner's transaction."""

from __future__ import annotations

from dataclasses import dataclass

from ..contracts import Rejected, encode, parse
from .diagnostic_codes import CODES, code

_KINDS = {"reading", "answer", "computation", "schedule", "attachment"}
_RESULTS = {"completed", "failed", "partial", "needs_input"}


@dataclass(frozen=True)
class Outcome:
    kind: str
    result: str
    safe_code: str

    @classmethod
    def from_result(cls, kind, gap=""):
        if not gap or gap == "ok":
            return cls(kind, "completed", "ok")
        if gap == "media_partial":
            return cls(kind, "partial", gap)
        pending = gap in ("reminder_conditional", "reminder_missing_time", "reminder_missing_text")
        return cls(kind, "needs_input" if pending else "failed", code(gap))


def _packets(db, run):
    text, media = [], []
    for part, kind, position, actual in db.execute(
        "SELECT o.part,o.kind,p.position,o.actual FROM outbox o LEFT JOIN presentations p "
        "ON p.s=o.s AND p.item=o.id WHERE o.s=? AND o.run=? ORDER BY o.part,p.position",
        (run["s"], run["id"]),
    ):
        if (
            type(part) is not int
            or part < 0
            or (position is not None and (type(position) is not int or position < 1))
        ):
            raise Rejected("invalid_packet")
        entry = {"part": part}
        if position == 1 and kind == "forward_bundle" and actual and parse(actual).get("caption"):
            text.append(entry.copy())
        if position is not None:
            entry["position"] = position
        (media if kind in ("image", "video", "file", "forward_bundle") else text).append(entry)
    return text, media


def record(outcomes, db, run, action):
    if not 2 <= len(outcomes) <= len(_KINDS) or len({o.kind for o in outcomes}) != len(outcomes):
        raise Rejected("invalid_output")
    primary, attachments = _packets(db, run)
    for n, outcome in enumerate(outcomes, 1):
        kind, result, reason = outcome.kind, outcome.result, outcome.safe_code
        if (
            kind not in _KINDS
            or result not in _RESULTS
            or reason not in CODES
            or (result == "completed") != (reason == "ok")
        ):
            raise Rejected("invalid_output")
        if kind == "schedule":
            created = (
                action in {"create","batch"}
                and db.execute(
                    "SELECT 1 FROM schedule_receipts WHERE s=? AND run=? AND live", (run["s"], run["id"])
                ).fetchone()
                is not None
            )
            if created != (result == "completed"):
                raise Rejected("invalid_output")
        parts = primary
        if kind == "attachment":
            if bool(attachments) != (result == "completed" or result == "partial" and reason == "media_partial"):
                raise Rejected("invalid_packet")
            parts = attachments
        db.execute(
            "INSERT INTO goal_results(s,run,revision,ordinal,kind,result,safe_code,parts) VALUES(?,?,?,?,?,?,?,?)",
            (run["s"], run["id"], run["revision"], n, kind, result, reason, encode(parts)),
        )
