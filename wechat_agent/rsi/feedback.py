"""Trusted, scoped signal extraction. Persist only structured feedback after commit."""
from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass

from wechat_agent.rsi.lessons import detect_capability_refusal, detect_feedback_signal


@dataclass(frozen=True)
class Feedback:
    scope_id: str
    event_id: str
    actor_id: str
    kind: str
    note: str
    turn_id: str = ""
    lesson_refs: tuple[str, ...] = ()
    operations: tuple[tuple[str, bool | None, bool], ...] = ()
    attribution: str = "unattributed"


class FeedbackRecorder:
    def __init__(self, store):
        self.store = store

    def __call__(self, signal: Feedback):
        ops = [{"tool": tool, "ok": ok, **({"authorized": auth} if auth is not None else {})}
               for tool, auth, ok in signal.operations]
        self.store.record_feedback(
            scope_id=signal.scope_id, event_id=signal.event_id, actor_id=signal.actor_id,
            turn_id=signal.turn_id, lesson_refs=signal.lesson_refs, observed_ops=ops,
            signal_kind=signal.kind, signal_note=signal.note, attribution=signal.attribution,
        )


class FeedbackTracker:
    """Keep short-lived text only in memory, scoped by both chat and actor."""

    def __init__(self):
        self._lock = threading.Lock()
        self._windows = OrderedDict()

    def capture(self, signals, *, scope, actor_id, event_id, prompt, result, lesson_refs,
                has_output, now, double_window):
        key = (scope.scope_id, actor_id)
        group = scope.scope_type == "group"
        normalized = re.sub(r"\s+", "", prompt).lower()
        with self._lock:
            history, previous = self._windows.pop(key, (deque(maxlen=6), None))
            while history and now - history[0][0] > 120:
                history.popleft()
            repeated = len(normalized) >= 4 and any(
                len(p) >= 4 and (p in normalized or normalized in p) for _, p in history
            )
            history.append((now, normalized[:120]))
            double = False
            if group and has_output:
                double = previous and previous[1] != event_id and now - previous[0] <= double_window
                previous = (now, event_id)
            self._windows[key] = history, previous
            if len(self._windows) > 4096:
                self._windows.popitem(last=False)

        ops = tuple((t.tool_name, t.authorized, t.ok) for t in result.tool_traces)

        def add(kind, note):
            signals.append(Feedback(scope.scope_id, event_id, actor_id, kind, note,
                                    f"turn-{event_id}", tuple(lesson_refs), ops))

        correction = detect_feedback_signal(prompt)
        if correction:
            add(correction, "explicit_user_pushback")
        failed = [name for name, auth, ok in ops if auth and not ok]
        if failed:
            add("tool_execution_failure", "failed_tools:" + ",".join(failed[:4]))
        if group and detect_capability_refusal(result.final_text):
            add("capability_refusal", "bot_final_reply_capability_limited")
        if double:
            add("double_reply_burst", "two_completed_turns_within_window")
        if repeated and not correction:
            add("rapid_repeat_followup", "same_user_repeated_request_within_120s")

    @staticmethod
    def capture_undo(signals, db, scope_id, actor_id, event_id, tool):
        if tool not in ("forget", "delete_reminder"):
            return
        with db.read() as conn:
            recent = conn.execute(
                "SELECT turn_id FROM turns WHERE scope_id=? AND actor_id=? AND created_at>=? "
                "ORDER BY id DESC LIMIT 1", (scope_id, actor_id, time.time() - 600),
            ).fetchone()
        if recent:
            signals.append(Feedback(scope_id, event_id, actor_id, f"quick_{tool}", "undo within 600s",
                                    str(recent["turn_id"]), operations=((tool, None, True),), attribution=""))
