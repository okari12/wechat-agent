"""Immutable result shared by command, model and background reply paths."""
from dataclasses import dataclass

from wechat_agent.core.loop import ToolCallTrace


@dataclass(frozen=True)
class ProcessOutcome:
    accepted: bool
    duplicate: bool = False
    ambient_only: bool = False
    rate_limited: bool = False
    reply_text: str = ""
    outbound_ids: tuple[str, ...] = ()
    reason: str = ""
    tool_traces: tuple[ToolCallTrace, ...] = ()
    active_lesson_refs: tuple[str, ...] = ()
    input_tokens: int = 0
    output_tokens: int = 0
