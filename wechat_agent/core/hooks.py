"""Optional, process-local observers. Decisions and delivery stay in the core."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Callable

from wechat_agent.rsi.feedback import Feedback, FeedbackRecorder

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TurnCommitted:
    event_id: str
    turn_id: str
    scope_type: str
    outbound_ids: tuple[str, ...]
    input_tokens: int
    output_tokens: int
    tool_count: int
    committed_at: float


@dataclass(frozen=True)
class CommandCommitted:
    event_id: str
    scope_type: str
    command_name: str
    authorized: bool
    ok: bool
    outbound_ids: tuple[str, ...]
    committed_at: float


def observe(stage, callback, *args, **kwargs):
    """No arguments, event identifiers or exception messages in diagnostics."""
    if callback is None:
        return
    start = time.monotonic()
    try:
        callback(*args, **kwargs)
    except Exception as exc:
        log.warning("observer=%s failed=%s", stage, type(exc).__name__)
    finally:
        elapsed = time.monotonic() - start
        if elapsed >= 0.05:
            log.warning("observer=%s elapsed_ms=%d", stage, elapsed * 1000)


@dataclass(frozen=True)
class SessionHooks:
    after_turn_commit: tuple[Callable[[TurnCommitted], None], ...] = ()
    after_command_commit: tuple[Callable[[CommandCommitted], None], ...] = ()
    collect_feedback: bool = True

    def __post_init__(self):
        object.__setattr__(self, "after_turn_commit", tuple(self.after_turn_commit))
        object.__setattr__(self, "after_command_commit", tuple(self.after_command_commit))

    def dispatch(self, event):
        if isinstance(event, TurnCommitted):
            name, callbacks = "after_turn_commit", self.after_turn_commit
        elif isinstance(event, CommandCommitted):
            name, callbacks = "after_command_commit", self.after_command_commit
        else:
            return
        for index, callback in enumerate(callbacks):
            observe(f"{name}[{index}]", callback, event)


@dataclass
class Completion:
    """One invocation, never shared between concurrent or coalesced callers."""
    event: TurnCommitted | CommandCommitted | None = None
    feedback: list[Feedback] = field(default_factory=list)

    def flush(self, hooks: SessionHooks, record: FeedbackRecorder) -> None:
        hooks.dispatch(self.event)
        if hooks.collect_feedback:
            for signal in self.feedback:
                observe("record_feedback", record, signal)
