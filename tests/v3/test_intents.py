import json
from datetime import timedelta

import pytest

from evals.v3.scenarios import MONDAY
from wechat_agent.v3.app import Message
from wechat_agent.v3.scheduling.calendar import stamp

from .support import ALICE, MONTH, ROOM, ask, bind, deliver


def test_recent_count_uses_exact_messages_before_request_even_with_equal_timestamps(rig):
    at = stamp(MONDAY)
    rig.app.backfill(ROOM, [Message(str(i), "bob", f"决定 {i}", at) for i in range(12)])
    rig.app.backfill(ROOM, [Message("bot", "bot", "自发", at, kind="bot"),
                            Message("slash", ALICE, "/旧入口", at)])
    bind(rig.app, ROOM, ALICE, "r", {"action": "report", "period": "recent", "count": 3})
    rig.model.replies.extend([{}])
    run = rig.app.receive(ROOM, Message("r", ALICE, "总结最后三条", rig.now[0], True))
    rig.app.backfill(ROOM, [Message("late", "bob", "后来补录", at)])
    assert rig.app.work_one() == run
    report = rig.app.report(ROOM, run)
    assert report["start"] == at and report["total"] == 3
    assert "最近 3 条" in deliver(rig).text
    rows = json.loads(rig.model.calls[-1]["messages"][0]["content"])
    assert [r[-1] for r in rows] == ["决定 9", "决定 10", "决定 11"]


@pytest.mark.parametrize("period,count", [("today", 3), ("recent", 0), ("recent", True),
                                           ("recent", "20"), ("recent", 1001)])
def test_count_does_not_widen_time_range(rig, period, count):
    run = ask(rig, "r", "总结最近的消息", {"action": "report", "period": period, "count": count})
    assert rig.app.report(ROOM, run) is None
    assert not rig.model.calls


def test_yesterday_with_tasks_keeps_evidence_for_decisions_and_todos(rig):
    yesterday = int((MONDAY + timedelta(days=10, hours=12)).timestamp() * 1000)
    rig.app.backfill(ROOM, [Message("a", ALICE, "明天补文档", yesterday),
                            Message("b", ALICE, "已完成校对", yesterday + 1)])
    bind(rig.app, ROOM, ALICE, "r", {"action": "report", "period": "yesterday", "focus": "tasks"})
    rig.model.replies.extend(
        [
            {
                "topics": [
                    {"title": "文档", "body": "次日补文档", "refs": [1], "kind": "todo"},
                    {"title": "校对", "body": "校对已完成", "refs": [2], "kind": "decision"},
                    {"title": "错误", "body": "没有依据", "refs": [0], "kind": "todo"},
                ]
            }
        ]
    )
    run = rig.app.receive(ROOM, Message("r", ALICE, "总结昨天，最后说待办", rig.now[0], True))
    rig.app.work_one()
    report = rig.app.report(ROOM, run)
    assert [t["sources"] for t in report["topics"]] == [["b"], ["a"]]
    assert "待办" in rig.model.calls[0]["instructions"]
    text = deliver(rig).text
    assert "已完成" in text and "待办" in text and "没有依据" not in text


def test_clarification_names_only_own_choices(rig):
    rig.app.manage(ROOM, ALICE, "a", MONTH)
    rig.app.manage(ROOM, ALICE, "b", dict(MONTH, text="查进度"))
    rig.app.grant(ROOM, "other", {"schedule.repeat"})
    rig.app.manage(ROOM, "other", "c", dict(MONTH, text="私有内容"))
    ask(rig, "r", "改成五号", {"action": "clarify", "reason": "which_job"})
    text = deliver(rig).text
    assert "发月报" in text and "查进度" in text and "私有内容" not in text
    assert len(rig.app.jobs(ROOM, ALICE)) == 2
