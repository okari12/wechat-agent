"""Calendar rules are evaluated on the original Asia/Shanghai clock, in integer ms."""
from __future__ import annotations

import calendar
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone

CN = timezone(timedelta(hours=8))
DAY = 86_400_000
PERIODS = ("today", "yesterday", "this_week", "previous_week", "rolling_week", "this_month", "previous_month")


def local(ms: int) -> datetime:
    seconds, remainder = divmod(ms, 1000)
    return datetime.fromtimestamp(seconds, CN).replace(microsecond=remainder * 1000)


def stamp(value: datetime) -> int:
    if value.tzinfo is None:
        raise ValueError("timezone_required")
    return (value - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(milliseconds=1)


def display(ms: int) -> str:
    return local(ms).strftime("%Y-%m-%d %H:%M")


def window(period: str, anchor: int) -> tuple[int, int]:
    today = local(anchor).replace(hour=0, minute=0, second=0, microsecond=0)
    monday = stamp(today - timedelta(days=today.weekday()))
    if period == "today":
        return stamp(today), anchor
    if period == "yesterday":
        return stamp(today) - DAY, stamp(today)
    if period == "this_week":
        return monday, anchor
    if period == "previous_week":
        return monday - 7 * DAY, monday
    if period in ("this_month", "previous_month"):
        month = today.replace(day=1)
        if period == "this_month":
            return stamp(month), anchor
        return stamp((month - timedelta(days=1)).replace(day=1)), stamp(month)
    if period == "rolling_week":
        return anchor - 7 * DAY, anchor
    raise ValueError("invalid_period")


def number(value, first, last):
    if type(value) is not int or not first <= value <= last:
        raise ValueError("invalid_number")
    return value


@dataclass(frozen=True)
class Rule:
    kind: str
    hour: int = 9
    minute: int = 0
    day: int | str | None = None
    weekday: int | None = None

    @classmethod
    def parse(cls, data: dict) -> Rule:
        if not isinstance(data, dict) or data.get("kind") not in ("daily", "weekly", "monthly"):
            raise ValueError("invalid_rule")
        fields = {"kind", "hour", "minute"}
        if data["kind"] == "monthly":
            fields.add("day")
            if data.get("day") != "last":
                number(data.get("day"), 1, 31)
        if data["kind"] == "weekly":
            fields.add("weekday")
            number(data.get("weekday"), 1, 7)
        if data.keys() - fields:
            raise ValueError("unexpected_field")
        number(data.get("hour", 9), 0, 23)
        number(data.get("minute", 0), 0, 59)
        return cls(**data)

    def fields(self):
        return {k: v for k, v in asdict(self).items() if v is not None}

    def next_after(self, after: int) -> int:
        dt = local(after)
        candidate = dt.replace(hour=self.hour, minute=self.minute, second=0, microsecond=0)
        if self.kind == "daily":
            return stamp(candidate) + (DAY if candidate <= dt else 0)
        if self.kind == "weekly":
            candidate += timedelta(days=(self.weekday - dt.isoweekday()) % 7)
            return stamp(candidate) + (7 * DAY if candidate <= dt else 0)
        for offset in range(3):
            year, month = divmod(dt.year * 12 + dt.month - 1 + offset, 12)
            last = calendar.monthrange(year, month + 1)[1]
            day = last if self.day == "last" else self.day
            if day <= last:
                value = candidate.replace(year=year, month=month + 1, day=day)
                if value > dt:
                    return stamp(value)
        raise ValueError("invalid_month")

    def latest(self, now: int) -> int:
        """Last real occurrence at or before now. Bound the work after long outages."""
        dt = local(now)
        candidate = dt.replace(hour=self.hour, minute=self.minute, second=0, microsecond=0)
        if self.kind != "monthly":
            if self.kind == "weekly":
                candidate -= timedelta(days=(dt.isoweekday() - self.weekday) % 7)
            if candidate > dt:
                candidate -= timedelta(days=7 if self.kind == "weekly" else 1)
            return stamp(candidate)
        for offset in range(3):
            year, month = divmod(dt.year * 12 + dt.month - 1 - offset, 12)
            last = calendar.monthrange(year, month + 1)[1]
            day = last if self.day == "last" else self.day
            if day <= last:
                value = candidate.replace(year=year, month=month + 1, day=day)
                if value <= dt:
                    return stamp(value)
        raise ValueError("invalid_month")

    def cron(self) -> str | None:
        # Last-day semantics do not fit a standard five-field cron expression.
        if self.day == "last":
            return None
        day = self.day if self.kind == "monthly" else "*"
        weekday = self.weekday % 7 if self.kind == "weekly" else "*"
        return f"{self.minute} {self.hour} {day} * {weekday}"

    def label(self) -> str:
        prefix = "每天"
        if self.kind == "monthly":
            prefix = "每月最后一天" if self.day == "last" else f"每月{self.day}号"
        elif self.kind == "weekly":
            prefix = "每周" + "一二三四五六日"[self.weekday - 1]
        return f"{prefix} {self.hour:02}:{self.minute:02}"
