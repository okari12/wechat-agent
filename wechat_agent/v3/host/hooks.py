"""Optional trusted projections. No plugin discovery, model calls or persistent side effects."""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from queue import Empty, Queue
from threading import BoundedSemaphore, Thread, local
from time import monotonic

from ..contracts import Rejected, encode

_CALLBACK = local()


def require_host():
    if getattr(_CALLBACK, "running", False):
        raise Rejected("hook_reentry")


@dataclass(frozen=True)
class Hint:
    key: str
    value: str


@dataclass(frozen=True)
class View:
    query: str
    sources: tuple[Hint, ...]
    remaining: int


@dataclass(frozen=True)
class Hook:
    name: str
    select: Callable[[View], tuple[str, ...]]
    priority: int = 100
    max_ms: int = 50
    max_bytes: int = 640
    api_rev: int = 1


@dataclass(frozen=True)
class Projection:
    selected: tuple[Hint, ...]
    issues: tuple[tuple[str, str], ...]


def _run(hook, view, slot, timeout):
    if not slot.acquire(blocking=False):
        return (), "busy"
    reply = Queue(maxsize=1)

    def call():
        _CALLBACK.running = True
        try:
            keys = hook.select(view)
            reply.put((keys, ""))
        except Exception:  # noqa: BLE001 - Hook failures must not affect other hooks.
            reply.put(((), "error"))
        finally:
            slot.release()

    try:
        Thread(target=call, daemon=True, name="v3-context").start()
    except RuntimeError:
        slot.release()
        return (), "busy"
    try:
        return reply.get(timeout=timeout)
    except Empty:
        return (), "timeout"


class ContextHooks:
    def __init__(self, hooks: tuple[Hook, ...]):
        self.items = sorted(hooks, key=lambda h: (h.priority, h.name))
        self.slots = {}
        for hook in self.items:
            if (not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", hook.name) or hook.name in self.slots
                    or not callable(hook.select) or hook.api_rev != 1
                    or not 0 < hook.max_ms <= 50 or not 0 < hook.max_bytes <= 2048):
                raise ValueError("invalid_context_hook")
            self.slots[hook.name] = BoundedSemaphore(1)

    def enrich(self, query, sources: tuple[Hint, ...], *, allowance=1024, timeout=0.1):
        require_host()
        known = {hint.key: hint for hint in sources}
        if not sources:
            return Projection((), ())
        if len(known) != len(sources):
            raise ValueError("ambiguous_source")
        chosen, issues = {}, []
        until = monotonic() + min(timeout, 0.1)
        for hook in self.items:
            wait = min(hook.max_ms / 1000, until - monotonic())
            if wait <= 0:
                issues.append((hook.name, "timeout"))
                break
            view = View(query, sources, allowance)
            ids, error = _run(hook, view, self.slots[hook.name], wait)
            if not error:
                if (type(ids) is not tuple or len(ids) > len(known)
                        or any(type(k) is not str or k not in known for k in ids)):
                    error = "invalid"
                else:
                    size = len(encode({k: known[k].value for k in ids}).encode("utf-8"))
                    if size > min(allowance, hook.max_bytes):
                        error = "oversize"
            if error:
                issues.append((hook.name, error))
                continue
            for key in ids:
                chosen.setdefault(key, known[key])
            allowance -= size
        return Projection(tuple(chosen.values()), tuple(issues))


def _report_hint(view):
    return tuple(h.key for h in view.sources if h.key == "last_report")


DEFAULT_HOOKS = (Hook("recent_report", _report_hint),)
