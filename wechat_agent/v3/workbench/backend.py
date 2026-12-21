"""One isolated Monty worker per computation. No CPython execution of model code."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path
from typing import Protocol

from ..contracts import Rejected

VERSION = "1.7.0"
_GUEST_ERRORS = frozenset(
    {
        "ArithmeticError",
        "AssertionError",
        "AttributeError",
        "IndexError",
        "KeyError",
        "ModuleNotFoundError",
        "ImportError",
        "NameError",
        "NotImplementedError",
        "TypeError",
        "ValueError",
        "ZeroDivisionError",
        "OverflowError",
        "SyntaxError",
        "UnboundLocalError",
        "PermissionError",
    }
)


@dataclass(frozen=True)
class Result:
    value: object = None
    code: str = "ok"
    error: str = ""
    line: int = 0
    outputs: tuple[bytes, ...] = ()


class Backend(Protocol):
    identity: str

    def compute(self, code: str, inputs: dict, *, anchor: int, timeout: float) -> Result: ...


def _failure(exc):
    error = type(exc.exception()).__name__
    if error in ("MemoryError", "TimeoutError", "RecursionError"):
        return Result(code="compute_limit")
    frames = exc.traceback()
    line = frames[-1].line if frames else 0
    return Result(
        code="compute_error",
        error=error if error in _GUEST_ERRORS else "RuntimeError",
        line=line if isinstance(line, int) and 0 < line <= 4096 else 0,
    )


@dataclass(frozen=True)
class MontyBackend:
    binary: Path
    identity: str = "monty-" + VERSION

    @classmethod
    def installed(cls):
        try:
            runtime = metadata.distribution("pydantic-monty-runtime")
            if runtime.version != VERSION or metadata.version("pydantic-monty-client") != VERSION:
                raise ValueError("sandbox_version")
            filename = "monty.exe" if os.name == "nt" else "monty"
            path = next(
                runtime.locate_file(p).resolve(strict=True) for p in runtime.files or () if p.name == filename
            )
            if not path.is_file() or not os.access(path, os.X_OK):
                raise ValueError("sandbox_unavailable")
            return cls(path)
        except (ImportError, OSError, StopIteration):
            raise ValueError("sandbox_unavailable") from None

    def compute(self, code, inputs, *, anchor, timeout):
        import pydantic_monty as monty

        if timeout < 1:
            return Result(code="budget_exhausted")
        limits = {
            "max_feed_duration_secs": min(0.8, timeout / 2),
            "max_turn_duration_secs": min(0.8, timeout / 2),
            "max_memory": 16 * 1024 * 1024,
            "max_recursion_depth": 80,
            "max_suspensions": 8,
            "max_total_sleep_secs": 0,
        }
        clock = datetime.fromtimestamp(anchor / 1000, timezone.utc)
        policy = {"sleep": "zero", "process_time": "zero", "datetime": clock, "timezone": "Asia/Shanghai"}

        def no_console(*args):
            # Only the last expression is a result. No print stream escapes into logs or the model.
            raise ValueError("use_last_expression")

        try:
            with (
                monty.Monty(
                    binary_path=self.binary,
                    max_processes=1,
                    max_checkouts_per_worker=1,
                    request_timeout=min(timeout, 2.0),
                    checkout_timeout=min(timeout, 1.0),
                ) as pool,
                pool.checkout(limits=limits, os_policy=policy) as session,
            ):
                return Result(session.feed_run(code, inputs=inputs, print_callback=no_console))
        except (monty.MontySyntaxError, monty.MontyRuntimeError) as exc:
            return _failure(exc)
        except TimeoutError:
            return Result(code="compute_limit")
        except (monty.MontyError, OSError, ValueError, OverflowError, RecursionError):
            raise Rejected("service_unavailable") from None
