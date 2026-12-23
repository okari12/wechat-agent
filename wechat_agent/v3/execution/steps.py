"""Validate a whole model batch before dispatch, then fence every individual operation."""

from __future__ import annotations

from ..activity import diagnostics
from ..contracts import MissingCapability, Rejected, encode
from ..intake import interrupts
from ..persistence.runtime import claim_inline_share
from .task import MAX_TOOLS, Task
from .tools import LOCAL_CHANGE, Tool, argument_hint, normalize


def accept(task: Task, calls, offered: dict[str, Tool], transcript):
    if not 0 < len(calls) <= MAX_TOOLS - task.used:
        raise Rejected("budget_exhausted")
    # IDs pair messages inside a single provider history. Operation signatures survive a restart.
    ids = {c["id"] for msg in transcript if msg["role"] == "assistant" for c in msg["tool_calls"]}
    pending = []
    external, cost = False, 0
    exclusive = []
    for call in calls:
        tool = offered.get(call.name) if isinstance(call.name, str) else None
        if not (isinstance(call.call_id, str) and 0 < len(call.call_id) <= 256 and call.call_id not in ids
                and isinstance(call.arguments, dict)):
            raise Rejected("invalid_output")
        if not tool and len(calls) == 1 and task.tools.refusal and isinstance(call.name, str):
            # An unavailable tool cannot execute. Only a known capability can supply a reason.
            try:
                with task.turn.store.read() as db:
                    task.tools.refusal(db, task.run, call.name)
            except MissingCapability as exc:
                note = diagnostics.requirement(exc.feature, str(exc)) + "请只用本轮列出的工具。"
                refusal = {"safe_code": str(exc), "hint": note, "requirement": exc.feature}
                pending.append({"name": call.name, "id": call.call_id, "discarded": refusal})
                break
        if not tool or len(encode(call.arguments)) > tool.policy.max_chars:
            raise Rejected("invalid_output")
        args = normalize(call.arguments, tool.spec["function"]["parameters"])
        tool = tool.resolve(args)
        if tool.policy.exclusive:
            exclusive.append(tool.name)
        ids.add(call.call_id)
        pending.append(
            {
                "name": tool.name,
                "id": call.call_id,
                "args": args,
                "binding": tool.binding,
                "offered": tool.offered(args),
                "local_change": tool.policy == LOCAL_CHANGE,
            }
        )
        external |= tool.policy.external
        cost += tool.effort(args)
    # A local proposal conflicts with external work, but is not a second exclusive operation.
    changes = [op["name"] for op in pending if external and op["local_change"]]
    if (exclusive or changes) and len(calls) > 1:
        if len(exclusive) > 1 or len(changes) > 1 or task.state.get("split_once"):
            raise Rejected("multiple_changes")
        if not all(op["offered"] and offered[op["name"]].matches_offer(op["args"]) for op in pending):
            raise Rejected("invalid_output")
        for op in pending:
            candidate = offered[op["name"]].resolve(op["args"])
            if candidate.policy.exclusive and candidate.on_refusal:
                candidate.on_refusal()
        # The provider call is already metered. No tool in this rejected batch executed.
        note = f"上一批全部未执行。外查与写入、计算请分轮重新调用，{(exclusive or changes)[0]} 必须单独调用。"
        task.state.update(split_once=True, repair_note=note)
        task.save(split=True)
        return {"safe_code": "split_required", "hint": note}
    task.state.update(pending=pending, gained=False)
    task.state["work"] = task.state.get("work", 0) + cost
    promote = task.state["work"] >= 2 and not task.run["read"].get("heavy")
    transfer = False
    if (external or promote) and task.lane == "chat":
        if task.turn_lane is None:
            with task.turn.store.write() as db:
                transfer = not claim_inline_share(db, task.run, task.turn.clock())
        else:
            transfer = True
        task.lane = "share"
    task.save(len(calls), wake=task.turn.clock() if transfer else None, promote=promote)


def _attempt(task, op, tool):
    remaining = (task.deadline - task.turn.clock()) / 1000
    if remaining < 3:
        raise Rejected("budget_exhausted")
    if op.get("in_flight"):
        # The previous worker may already have crossed a paid boundary.
        return {"safe_code": "result_unknown"}
    if tool.policy.external or tool.intensive:
        task.resume_budget()
    if tool.policy.external:
        op["in_flight"] = True
        task.save()
    started = task.turn.clock()
    try:
        return tool.invoke(op["args"], min(tool.policy.timeout_s, remaining - 2))
    except Rejected as exc:
        if str(exc) not in ("invalid_arguments", "invalid_query"):
            raise
        return {"safe_code": str(exc), "hint": argument_hint(tool.spec, op["args"], exc.field)}
    finally:
        op["ms"] = op.get("ms", 0) + max(0, task.turn.clock() - started)


def _run(task, op):
    name, args = op["name"], op["args"]
    # A saved call alone cannot authorize a new implementation, changed backend, or withdrawn tool.
    tool = task.tools.current(task.observed).get(name)
    if tool:
        tool = tool.resolve(args)
    if not tool or op["binding"] != tool.binding:
        raise Rejected("missing_authorization")
    valid = op["offered"] and tool.offered(args)
    if valid and "buffered" in op:
        return op["buffered"]
    key = tool.signature(args) if valid else None
    if not valid or not tool.policy.repeatable and key in task.state["seen"]:
        if tool.on_refusal:
            tool.on_refusal()
        if not valid:
            return {"safe_code": "invalid_arguments", "hint": argument_hint(tool.spec, args)}
        return {"safe_code": "repeated_request"}
    reply = _attempt(task, op, tool)
    if reply["safe_code"] in ("invalid_arguments", "invalid_query") and not reply.get("hint"):
        reply["hint"] = argument_hint(tool.spec, args)
    now = task.turn.clock()
    if now >= task.deadline:
        raise Rejected("budget_exhausted")
    if "attempts" in op:
        reply["attempts"] = op["attempts"] + reply.get("attempts", [])
        if reply["safe_code"] in diagnostics.TRANSIENT:
            reply["retry_exhausted"] = True
    elif tool.policy.retry_read and reply["safe_code"] in diagnostics.TRANSIENT:
        delay = max(5200 if reply["safe_code"] == "rate_limited" else 600, reply.get("retry_ms", 0))
        if now + delay + 3000 < task.deadline:
            op.update(attempts=reply.get("attempts", []), in_flight=False, ready_at=now + delay)
            return None
    if tool.after:
        tool.after(args, reply)
    if tool.progress:
        task.gain(tool.progress(reply))
    task.state["seen"].append(key)
    return reply


def _group(tools, op):
    tool = tools.get(op["name"])
    if not tool or not op["offered"]:
        return ""
    tool = tool.resolve(op["args"])
    if (
        tool.binding != op["binding"]
        or not tool.policy.retry_read
        or not tool.read_group
        or not tool.offered(op["args"])
    ):
        return ""
    return tool.read_group(op["args"])


def _during_backoff(task, pending):
    """Use the wait once, in order of submission. Results are recorded in original call order."""
    if len(pending) != 2:
        return
    waiting, next_op = pending
    if "buffered" in next_op or "ready_at" in next_op or next_op.get("in_flight"):
        return
    tools = task.tools.current(task.observed)
    left, right = _group(tools, waiting), _group(tools, next_op)
    if not left or not right or left == right:
        return
    # Leave the first operation its retry and the model a terminal turn.
    if task.deadline - task.turn.clock() <= (tools[next_op["name"]].policy.timeout_s + 6) * 1000:
        return
    interrupts.check(task.turn, task.run)
    # _attempt persists both the cooldown and the second in-flight marker before external I/O.
    reply = _run(task, next_op)
    if reply is not None:
        next_op["buffered"] = reply


def drain(task: Task, messages=None):
    pending = task.state["pending"]
    while pending:
        interrupts.check(task.turn, task.run)
        op = pending[0]
        if op.get("ready_at", 0) > task.turn.clock():
            _during_backoff(task, pending)
            wake = op["ready_at"]
            task.save(wake=wake if task.turn.clock() < wake else None)
            continue
        reply = op["discarded"] if "discarded" in op else _run(task, op)
        if reply and reply.get("proposal") == "discarded":
            for rest in pending[1:]:
                if rest.get("local_change"):
                    rest["discarded"] = reply
        if reply is None:
            continue
        pending.pop(0)
        task.note(op["name"], reply)
        task.save(recorded=True, elapsed=op.get("ms", 0))
        if messages is not None:
            messages.append({"role": "tool", "tool_call_id": op["id"], "content": encode(reply)})
