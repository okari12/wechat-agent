"""Calendar arithmetic shared by the reminder tool and the durable scheduler."""
from __future__ import annotations

import calendar
import re
from datetime import datetime, timedelta, timezone

TZ_CN = timezone(timedelta(hours=8))
_WEEK = "一二三四五六日"
_MONTH = re.compile(r"monthly:(last|[1-9]|[12][0-9]|3[01])")


def next_monthly(after: datetime, day: str, hh: int, mm: int) -> datetime:
    """First real occurrence strictly after the boundary. Never drift on short months."""
    year, month = after.year, after.month
    for _ in range(3):  # Even the 31st exists at least once in any two adjacent months.
        end = calendar.monthrange(year, month)[1]
        date = end if day == "last" else int(day)
        if 1 <= date <= end:
            candidate = datetime(year, month, date, hh, mm, tzinfo=TZ_CN)
            if candidate > after:
                return candidate
        year, month = year + int(month == 12), month % 12 + 1
    raise ValueError("invalid monthly day")


def next_trigger(previous: float, repeat: str, now: float) -> float | None:
    """Coalesce missed occurrences, keeping the original local clock and calendar day."""
    if repeat in ("daily", "weekly"):
        interval = (1 if repeat == "daily" else 7) * 86400
        return previous + max(1, int((now - previous) // interval) + 1) * interval
    match = _MONTH.fullmatch(repeat)
    if match:
        old = datetime.fromtimestamp(previous, TZ_CN)
        after = datetime.fromtimestamp(max(now, previous), TZ_CN)
        return next_monthly(after, match[1], old.hour, old.minute).timestamp()
    return None


def repeat_label(repeat: str, dt: datetime) -> str:
    if repeat == "daily":
        return "每天"
    if repeat == "weekly":
        return "每周" + _WEEK[dt.weekday()]
    match = _MONTH.fullmatch(repeat)
    if not match:
        return ""
    day = match[1]
    if day == "last":
        return "每月最后一天"
    return f"每月{day}号" + ("，当月无此日则跳过" if int(day) > 28 else "")
