from datetime import timedelta

import pytest

from evals.v3.scenarios import MONDAY, history
from wechat_agent.v3.reports import Evidence, select, interpret, as_text


@pytest.mark.parametrize("skewed,days", [(False, 7), (True, 6)])
def test_full_count_and_every_active_day(skewed, days):
    result = select((Evidence(*row) for row in history(skewed)), limit=100)
    assert result.total == 4200 and result.people == 12
    assert len(result.rows) == 100
    assert len(result.coverage) == days
    assert all(n >= 1 for _, _, n in result.coverage)
    assert sum(n for _, n, _ in result.coverage) == 4200
    assert sum(result.hours) == 4200
    assert len({row.key for row in result.rows}) == 100
    if skewed:
        assert "e-1-0" in {r.key for r in result.rows}
    assert result == select((Evidence(*row) for row in history(skewed)), limit=100)


def test_derive_quote_and_attribution_from_evidence_only():
    sample = select([Evidence(*next(history(True)))])
    start = int(MONDAY.timestamp() * 1000)
    end = int((MONDAY + timedelta(days=7)).timestamp() * 1000)
    report = interpret(sample, start, end, {
        "topics": [{"title": "校对", "body": "周五完成", "refs": [1]},
                   {"title": "错误归因", "body": "不存在", "refs": [99]}],
        "quotes": [1, 99, True],
    })
    assert "确认周五完成校对" in as_text(report)
    assert report["topics"][0]["sources"] == ["e-0-0"]
    assert len(report["quotes"]) == 1
    assert "错误归因" not in as_text(report)
