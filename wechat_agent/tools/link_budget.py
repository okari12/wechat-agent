"""One absolute I/O deadline for a read-only link tool invocation."""
from __future__ import annotations

import threading
import time
from concurrent.futures import Future
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from functools import wraps

import httpx

from wechat_agent.core.video_limits import ReadLimits, read_analysis_limits
from wechat_agent.types import ToolResult


@dataclass
class ReadBudget:
    until: float
    limits: ReadLimits
    excerpt: str = ""
    url: str = ""
    missing_video: bool = False

    def remaining(self):
        return max(0.0, self.until - time.monotonic())

    def partial(self):
        # Do not repeat long, signed download URLs or push the excerpt out of a short finding.
        link = self.url if len(self.url) <= 160 and "?" not in self.url else ""
        note = f"视频或画面未获取，可点原链接查看 {link}".strip()
        return f"{note}\n{self.excerpt[:1600]}".strip()


_active: ContextVar[ReadBudget | None] = ContextVar("read_budget", default=None)
_slots = threading.BoundedSemaphore(8)


def active():
    return _active.get()


def checkpoint(url, excerpt):
    """Only call after validating and filtering the public page."""
    budget = active()
    if budget is not None:
        budget.url = url.replace("@", "＠")
        budget.excerpt = excerpt.strip().replace("@", "＠")


def timeout(cap, minimum=0.05):
    budget = active()
    if not budget:
        return cap
    available = budget.remaining()
    if available < minimum:
        raise TimeoutError("link_deadline")
    return min(cap, available)


def bounded(fn, *args, **kwargs):
    """Bound wall time even for DNS, slow streams or an uncooperative provider.

    Only the read/analysis operation may run here. Publication, DB updates and
    routing remain on the caller. There is no queue of work after a timeout.
    """
    budget = active()
    if not budget:
        return fn(*args, **kwargs)
    timeout(float("inf"))
    if not _slots.acquire(blocking=False):
        raise TimeoutError("link_reader_busy")
    outcome = Future()
    context = copy_context()

    def work():
        try:
            if not budget.remaining():
                raise TimeoutError("link_deadline")
            outcome.set_result(context.run(fn, *args, **kwargs))
        except BaseException as exc:
            outcome.set_exception(exc)
        finally:
            _slots.release()

    try:
        threading.Thread(target=work, daemon=True, name="link-reader").start()
    except BaseException:
        _slots.release()
        raise
    return outcome.result(timeout=budget.remaining())


def with_budget(handler):
    @wraps(handler)
    def wrapper(ctx, args):
        if active():
            return handler(ctx, args)
        now = time.monotonic()
        deadline = ctx.deadline_monotonic or now + getattr(ctx.config, "turn_timeout_s", 60.0)
        # Keep a small margin for the loop to package and commit the result.
        margin = min(2.0, max(0.15, (deadline - now) * 0.15))
        with ctx.db.read() as conn:
            limits, _ = read_analysis_limits(conn, ctx.config)
        until = deadline - margin
        if limits.timeout_s:
            until = min(until, now + limits.timeout_s)
        budget = ReadBudget(until, limits)
        token = _active.set(budget)
        try:
            return handler(ctx, args)
        except (TimeoutError, httpx.TimeoutException):
            msg = budget.partial() if budget.excerpt else "暂时没读到正文，可点原链接查看。"
            return ToolResult(ok=bool(budget.excerpt), data={"partial": True},
                              display_text=msg, llm_summary=msg,
                              error="" if budget.excerpt else "link_timeout")
        finally:
            _active.reset(token)

    return wrapper
