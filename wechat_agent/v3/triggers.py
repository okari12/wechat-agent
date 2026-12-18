"""Trusted calendar and interval arithmetic, independent of the execution loop."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re

from .calendar import CN, Rule, display, number, stamp
from .contracts import Rejected

MINUTE = 60_000


@dataclass(frozen=True)
class Once:
    at_ms: int
    kind = "at"

    def fields(self):
        return {"kind": self.kind, "at_ms": self.at_ms}

    def next_after(self, after):
        if self.at_ms <= after:
            raise Rejected("time_passed")
        return self.at_ms

    def latest(self, now):
        return self.at_ms

    def cron(self):
        return None

    def label(self):
        return "仅一次"


@dataclass(frozen=True)
class Interval:
    anchor: int
    minutes: int
    kind = "every"

    def fields(self):
        return {"kind": self.kind, "anchor": self.anchor, "minutes": self.minutes}

    def latest(self, now):
        step = self.minutes * MINUTE
        return self.anchor + (now - self.anchor) // step * step

    def next_after(self, after):
        return max(self.anchor, self.latest(after)) + self.minutes * MINUTE

    def cron(self):
        return None

    def label(self):
        return f"每{self.minutes}分钟"


def _cron(value):
    # Deliberately support exactly the calendars we can validate, edit and describe.
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,2} [0-9]{1,2} (\*|[0-9]{1,2}) \* (\*|[0-7])", value):
        raise Rejected("invalid_schedule")
    minute, hour, day, _, weekday = value.split()
    data = {"kind": "daily", "hour": int(hour), "minute": int(minute)}
    if day != "*" and weekday != "*":
        raise Rejected("invalid_schedule")
    if day != "*":
        data.update(kind="monthly", day=int(day))
    if weekday != "*":
        data.update(kind="weekly", weekday=int(weekday) or 7)
    return Rule.parse(data)


def requested(data, anchor, min_interval):
    """Accept human-facing fields only. Millisecond anchors come from the service."""
    if not isinstance(data, dict):
        raise Rejected("invalid_schedule")
    try:
        if data.get("kind") == "at":
            if data.keys() == {"kind", "after_minutes"}:
                return Once(anchor + number(data["after_minutes"], 1, 525_600) * MINUTE)
            if data.keys() == {"kind", "local"} and isinstance(data["local"], str):
                parsed = datetime.strptime(data["local"], "%Y-%m-%d %H:%M")
                instant = stamp(parsed.replace(tzinfo=CN))
                if parsed.year <= 2099 and display(instant) == data["local"]:
                    return Once(instant)
        if data.get("kind") == "every" and data.keys() == {"kind", "minutes"}:
            minutes = number(data["minutes"], 1, 525_600)
            if minutes < min_interval:
                raise Rejected("interval_too_short")
            return Interval(anchor, minutes)
        if data.get("kind") == "cron" and data.keys() == {"kind", "expression"}:
            return _cron(data["expression"])
        return Rule.parse(data)
    except Rejected:
        raise
    except (ValueError, OSError, OverflowError):
        raise Rejected("invalid_schedule") from None


def stored(data):
    if data["kind"] == "at":
        return Once(data["at_ms"])
    if data["kind"] == "every":
        return Interval(data["anchor"], data["minutes"])
    return Rule.parse(data)


def edit(previous, changes, anchor, min_interval):
    if not isinstance(changes, dict) or not changes:
        raise Rejected("invalid_arguments")
    kind = previous["kind"]
    if kind in ("at", "every"):
        if "kind" in changes:
            raise Rejected("invalid_arguments")
        return requested({"kind": kind, **changes}, anchor, min_interval)
    if changes.keys() - {"day", "weekday", "hour", "minute"}:
        raise Rejected("invalid_arguments")
    return requested({**previous, **changes}, anchor, min_interval)


def signature(data):
    return {k: v for k, v in data.items() if k != "anchor"}
