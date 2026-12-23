"""Bounded native tool loop. Business policy, evidence and delivery are owned by the host."""

from collections.abc import Callable
from dataclasses import dataclass

from ..contracts import Rejected, encode
from ..intake import interrupts
from ..persistence.runtime import check_lease, read_deadline
from ..policy import quota
from . import steps
from .submission import CommitPlan, Escalate, Repair
from .task import MAX_TOOLS, Task
from .tools import SELECT

FAST_MS, FINISH_MS, SOFT_TOOLS = 20_000, 15_000, 8


def _assistant(response, profile):
    calls = [{"type": "function", "id": c.call_id, "function": {"name": c.name, "arguments": encode(c.arguments)}}
             for c in response.tool_calls]
    row = {"role": "assistant", "content": None, "tool_calls": calls}
    if profile.protocol == "responses" and getattr(response, "continuation", ()):
        row["_response_items"] = response.continuation
    if profile.chat_continuation and getattr(response, "chat_continuation", None) is not None:
        row["reasoning_content"] = response.chat_continuation
    return row


def _check_connection(turn, run):
    profile = turn.native_read
    if not profile or run["read"]["connection"] != profile.key or any(
        getattr(turn.provider, k, v) != v for k, v in (("protocol", profile.protocol), ("meter_model", profile.model),
                                                   ("chat_continuation", profile.chat_continuation))):
        raise Rejected("service_unavailable")
    if turn.clock() >= read_deadline(run):
        raise Rejected("budget_exhausted")
    with turn.store.read() as db:
        key = run["s"], run["id"], run["revision"]
        if db.execute("SELECT 1 FROM pending_exchanges WHERE s=? AND run=? AND revision=?", key).fetchone():
            raise Rejected("result_unknown")


@dataclass(frozen=True)
class TextTurn:
    """No function calls or repair. The same exchange ends with text or silence."""

    instructions: str
    data: dict
    resolve: Callable
    timeout_ms: int = FAST_MS
    quick: Callable | None = None


class Loop:
    def __init__(self, turn, run, actions, lane, assemble):
        self.turn, self.run, self.actions, self.lane, self.assemble = turn, run, actions, lane, assemble
        if native := run.get("read"):
            _check_connection(turn, run)
        self.session, self.messages, self.original = assemble(turn, run, actions), [], None
        self.task = Task(turn, run, self.session.tools, lane) if native else None
        self.deadline = min(run["deadline"], self.task.started + FAST_MS if native else turn.clock() + self.session.timeout_ms)

    def _exchange(self, instructions, tools=(), *, deep=False, serial=False, reserve=0):
        task, session, profile = self.task, self.session, self.turn.native_read
        effort = ("medium" if deep and not self.original and not session.batch.closing else "low") if profile and profile.effort else None
        until = task.deadline if deep else self.deadline
        while True:
            if task:
                session.context.observe(self.messages, task.observed, instructions, tools)
            try:
                return self.turn.exchange(self.run, instructions, list(self.messages), tools,
                                          effort=effort, deadline=until - reserve, serial=serial)
            except Rejected as exc:
                if self.original and str(exc) in ("input_budget", "turn_budget", "daily_limit", "model_limit",
                                                   "cost_limit", "budget_exhausted", "model_unavailable"):
                    return self.original
                if task and str(exc) == "model_unavailable":
                    last = task.observed[-1]["result"] if task.observed else {}
                    if failure := session.batch.error or (last.get("safe_code") if last.get("requirement") else ""):
                        raise Rejected(failure) from exc
                if not task or str(exc) not in ("input_budget", "turn_budget") or not session.context.trim(self.messages, task.observed):
                    raise

    def _next(self):
        task, session = self.task, self.session
        with self.turn.store.read() as db:
            used = check_lease(db, self.run, now := self.turn.clock())["model_calls"]
            left, soft = quota.plan(db, self.run, now, self.turn.budget, used)
        remaining, state = task.deadline - now, task.state
        closed = state.get("text_only") or session.batch.closing or task.used >= MAX_TOOLS or remaining < 6000
        offered = {} if closed else task.tools.current(task.observed)
        terminal = {n: t for n, t in offered.items() if t.policy is SELECT and t.terminal}
        note = "请优先收尾，够答就直接回。" if used >= 5 or task.used >= SOFT_TOOLS else ""
        closing = soft or closed or left <= 1 or remaining <= FINISH_MS or (left == 2 and session.batch.items and terminal)
        if closing or state["stall"] >= 2:
            alternate = {} if closing else task.alternate(offered)
            offered, closing = terminal | alternate, not alternate
            note = "请收尾。要发的图或视频现在选好，直接给出回答。" if closing else "本地没查到，换公开关键词再查一次，别外传群聊内容。"
        response = self._exchange(
            session.context.instructions + ("" if state.get("text_only") else note) + state.pop("repair_note", ""), [t.spec for t in offered.values()],
            deep=bool(used or session.complex or now - task.started >= FAST_MS),
            reserve=3000 if closing and offered and left > 1 else 1000 if self.original else 0,
            serial=state["stall"] >= 2 or any(t.serial or state.get("split_once") and t.policy.exclusive for t in offered.values()))
        session.context.validate()
        previous = state.get("repair_coverage", -1)
        state["final_selection"] = left == 1 and bool(offered and getattr(response, "tool_calls", ()))
        return response, offered, not closing and previous is not None and len(state["coverage"]) > previous

    def execute(self) -> CommitPlan:
        task, session = self.task, self.session
        interrupts.check(self.turn, self.run)
        if not task:
            payload, _ = self.turn.budget.fit("answer", session.instructions, session.data)
            self.messages.append({"role": "user", "content": payload})
            text = (session.quick and session.quick()) or self._exchange(session.instructions).content
            interrupts.check(self.turn, self.run)
            prepared = session.resolve(text)
            if isinstance(prepared, Escalate):
                return Loop(self.turn, self.run, self.actions, self.lane, self.assemble).execute()
            return CommitPlan(self.deadline, prepared=prepared)
        if task.state.get("stopped"):
            return session.prepare(task)
        if not task.used and session.initial:
            steps.accept(task, session.initial, task.tools.current(), self.messages)
        steps.drain(task)
        if direct := session.direct(task):
            return direct
        if task.observed:
            session.context.data["previous_observations"] = list(task.observed)
        self.messages.append(session.context.first())
        while not task.state.get("final_selection"):
            interrupts.check(self.turn, self.run)
            response, offered, can_retry = self._next()
            if calls := getattr(response, "tool_calls", ()):
                refusal = steps.accept(task, calls, offered, self.messages)
                self.messages.append(_assistant(response, self.turn.native_read))
                if refusal:
                    self.messages.extend({"role": "tool", "tool_call_id": c.call_id, "content": encode(refusal)} for c in calls)
                else:
                    steps.drain(task, self.messages)
                continue
            result = session.resolve(task, response.content, can_retry=can_retry)
            if not isinstance(result, Repair):
                return result
            if not can_retry:
                raise Rejected("invalid_output")
            earned = None if "repair_coverage" in task.state else len(task.state["coverage"])
            task.state.update(repair_note=result.prompt, repair_coverage=earned, text_only=bool(result.draft))
            if result.draft:
                self.original = response
                self.messages.append({"role": "assistant", "content": result.draft, "tool_calls": []})
            task.save()
        return session.resolve(task, "", can_retry=False)
