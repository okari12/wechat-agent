from datetime import timedelta

import pytest

from evals.v3.scenarios import MONDAY, history
from wechat_agent.v3.reporting.reports import Evidence, as_text, interpret, select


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


def test_one_progress_topic_can_cite_every_observation_in_the_sample():
    entries = [Evidence(f"k{i}", f"actor{i%2}", f"第{i+1}份", 1000 + i, ("乙", "丙")[i%2])
               for i in range(18)]
    topic = {"title": "校对进度", "kind": "discussion", "body": "进度更新到第18份。", "refs": list(range(1, 19))}
    result = interpret(select(entries), 0, 2000, {"topics": [topic]})
    assert len(result["topics"]) == 1
    saved, = result["topics"]
    assert saved["sources"] == [e.key for e in entries]
    assert (saved["first_at"], saved["last_at"]) == (1000, 1017)
    assert saved["members"] == ["乙", "丙"]
    assert "校对进度" in as_text(result) and "乙、丙" in as_text(result)
    assert "actor" not in as_text(result)
    for invalid in (19, 0, False, "1", 1.0, None):
        bad = dict(topic, refs=topic["refs"]+[invalid])
        assert not interpret(select(entries), 0, 2000, {"topics": [bad]})["topics"]


def test_topic_members_are_from_verified_messages_and_not_guessed_from_the_whole_group():
    entries = [
        Evidence("a", "internal-1", "提议", 100, "之前的名字"),
        Evidence("b", "internal-2", "同意", 110, "13900001111"),
        Evidence("c", "internal-3", "别的主题", 120, "另一人"),
        Evidence("d", "internal-1", "定了", 130, "云朵"),
    ]
    topic = {"title": "安排", "body": "已确认", "refs": [4, 2, 1, 1]}
    result = interpret(select(entries),0,200, {"topics":[topic]})
    saved, = result["topics"]
    assert len(saved["members"]) == 2 and "云朵" in saved["members"]
    text = as_text(result)
    assert all(v not in text for v in ("另一人", "13900001111", "internal-", "之前的名字"))
    assert "云朵" in text
    spoofed = dict(topic, members=["冒名"])
    assert not interpret(select(entries),0,200, {"topics":[spoofed]})["topics"]
