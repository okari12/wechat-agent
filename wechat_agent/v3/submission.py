"""Prepared material is independent of any state change. Only Runner can apply both."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .contracts import Rejected


@dataclass(frozen=True)
class Partial:
    """A missing deliverable. Keep independently verified material and append this explanation."""
    notice: str


@dataclass(frozen=True)
class Reply:
    text: str = ""
    asset: str = ""
    report_id: str = ""
    derived: bool = False
    kind: str | None = None
    attachments: tuple = ()
    on_commit: Callable | None = None
    shared: bool = False


@dataclass(frozen=True)
class Route:
    layout: str = "auto"
    reply_to: str = ""
    mentions: tuple[str, ...] = ()

    def check(self, rows):
        if self.layout not in ("auto", "direct", "bundle") or len(self.mentions) > 3:
            raise Rejected("invalid_arguments", field="mention_user_ids" if len(self.mentions) > 3 else "layout")
        if self.reply_to not in ("", "none") and not any(r["reply_to"] == self.reply_to for r in rows):
            raise Rejected("invalid_arguments", field="reply_to")
        if set(self.mentions) - {r["member"] for r in rows if "member" in r}:
            raise Rejected("permission_denied")

    @classmethod
    def parse(cls, args, rows):
        layout = args.get("layout", "auto")
        reply = args.get("reply_to", "")
        members = args.get("mention_user_ids", [])
        if (args.keys() - {"layout", "reply_to", "mention_user_ids", "asset_ids"}
                or "reply_to" in args and (not isinstance(reply, str) or not reply)
                or not isinstance(members, list) or not all(isinstance(m, str) for m in members)):
            raise Rejected("invalid_arguments")
        route = cls(layout, reply, tuple(dict.fromkeys(members)))
        route.check(rows)
        return route

    def declaration(self):
        fields = {"layout": self.layout, "reply_to": self.reply_to, "mention_user_ids": list(self.mentions)}
        return {key: value for key, value in fields.items() if value}


@dataclass(frozen=True)
class Selection:
    handles: tuple[str, ...]
    verify: Callable
    only: bool = False
    route: Route = Route()

    def checked(self, db, now):
        rows = self.verify(db, now)
        if tuple(r["handle"] for r in rows) != self.handles:
            raise Rejected("invalid_asset")
        return rows


@dataclass(frozen=True)
class CommitPlan:
    deadline: int
    prepared: Reply | None = None
    change: Callable | None = None
    selection: Selection | None = None
    summary: str = ""
    record_results: Callable | None = None

    def with_receipt(self, reply):
        if not self.summary:
            return reply.text
        if self.prepared is not None or not self.change or not reply.text:
            raise Rejected("invalid_output")
        # Preserve the entire host-generated receipt even if the model used the full text allowance.
        room = max(0, 1998 - len(reply.text))
        return self.summary[:room] + "\n\n" + reply.text

    def checked(self, db, now):
        if now >= self.deadline:
            raise Rejected("budget_exhausted")
        args = self.change(db, now) if self.change else {"action": "answer"}
        rows = self.selection.checked(db, now) if self.selection else ()
        return args, rows


@dataclass(frozen=True)
class Repair:
    prompt: str
    draft: str = ""  # Ephemeral, never put model prose in the checkpoint or instructions.
