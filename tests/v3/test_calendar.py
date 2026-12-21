from datetime import datetime

import pytest

from evals.v3.scenarios import CN, FRIDAY
from wechat_agent.v3.scheduling.calendar import Rule, window


def stamp(text):
    return int(datetime.fromisoformat(text).replace(tzinfo=CN).timestamp() * 1000)


@pytest.mark.parametrize("period,start,end", [
    ("today", "2026-12-18", "2026-12-18 21:00"),
    ("this_week", "2026-12-14", "2026-12-18 21:00"),
    ("previous_week", "2026-12-07", "2026-12-14"),
    ("rolling_week", "2026-12-11 21:00", "2026-12-18 21:00"),
])
def test_window_is_anchored_to_business_time(period, start, end):
    assert window(period, int(FRIDAY.timestamp() * 1000)) == (stamp(start), stamp(end))


@pytest.mark.parametrize("fields,after,expected", [
    ({"kind": "monthly", "day": 4}, "2026-12-18", "2027-01-04 09:00"),
    ({"kind": "monthly", "day": 31}, "2027-01-31 09:00", "2027-03-31 09:00"),
    ({"kind": "monthly", "day": "last"}, "2028-01-31 09:00", "2028-02-29 09:00"),
    ({"kind": "weekly", "weekday": 5, "hour": 21}, "2026-12-18 21:00", "2026-12-25 21:00"),
    ({"kind": "daily", "minute": 30}, "2026-12-18 09:29", "2026-12-18 09:30"),
])
def test_next_real_occurrence(fields, after, expected):
    assert Rule.parse(fields).next_after(stamp(after)) == stamp(expected)


@pytest.mark.parametrize("fields", [
    {"kind": "monthly", "day": day} for day in (0, 32, True, "5", None)
] + [{"kind": "weekly"}, {"kind": "daily", "hour": 24}, {"kind": "daily", "minute": 60},
     {"kind": "daily", "target": "other"}, {"kind": "daily", "day": 4}])
def test_reject_invalid_fields(fields):
    with pytest.raises(ValueError):
        Rule.parse(fields)
