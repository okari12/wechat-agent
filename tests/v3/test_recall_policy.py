"""Retrieval clues are disposable. They never grant new tools, authority or destinations."""
import json

import pytest

from evals.v3.scenarios import MONTHLY
from wechat_agent.v3.contracts import Message, Rejected

from .support import ALICE, MONTH, ROOM, bind, deliver


def question(rig, key, text, *responses):
    if responses and isinstance(responses[0], dict) and "action" in responses[0]:
        bind(rig.app, ROOM, ALICE, key, responses[0])
        responses = responses[1:]
    rig.model.replies.extend(responses)
    run = rig.app.receive(ROOM, Message(key, ALICE, text, rig.now[0], True))
    assert rig.app.work_one() == run
    return rig.app.status(ROOM, ALICE, run)


def test_empty_search_can_expand_terms_once_within_the_group(rig):
    rig.app.backfill(ROOM, [Message("r", "member", "我们最终选了每月按用量付费。", rig.now[0]-500)])
    result = question(rig, "q", "上次接口成本怎么定的",
                      {"action": "recall", "keyword": "成本"}, {"terms": ["付费", "用量"]},
                      {"text": "选了按用量付费。", "refs": [1]})
    message = deliver(rig).text
    assert "按用量付费" in message
    assert result["model_calls"] == 2 and "成本" not in str(result)
    assert result["reason"] == "recall"
    assert not rig.app.memories(ROOM, ALICE)


def test_existing_hits_and_off_mode_do_not_burn_an_extra_call(rig):
    rig.app.backfill(ROOM, [Message("r", "member", "最后选按量计费", rig.now[0]-50)])
    result = question(rig, "q", "计费怎么说", {"action": "recall", "keyword": "计费"},
                      {"text": "按量计费", "refs": [1]})
    assert result["model_calls"] == 1
    deliver(rig)
    rig.app.set_recall(ROOM, mode="off")
    missing = question(rig, "q2", "成本怎么定", {"action": "recall", "keyword": "成本"})
    assert missing["model_calls"] == 0 and "没有找到" in deliver(rig).text


def test_always_mode_is_per_turn_not_per_tool_retry_or_ordinary_event(rig):
    rig.app.set_recall(ROOM, mode="always", max_daily=1, timeout_ms=1000)
    rig.app.backfill(ROOM, [Message("r", "member", "确认按量计费", rig.now[0]-50)])
    assert rig.app.work_one() is None and not rig.model.calls
    result = question(
        rig,
        "q",
        "之前怎么决定成本",
        {"action": "recall", "keyword": "成本"},
        {"terms": ["计费"]},
        {"text": "按量计费", "refs": [1]},
    )
    assert "按量计费" in deliver(rig).text
    assert result["model_calls"] == 2
    assert rig.model.calls[0]["timeout_s"] <= 1
    assert "确认按量计费" in str(rig.model.calls[1])
    assert not rig.app.memories(ROOM, ALICE)
    result = question(rig, "q2", "找费用", {"action": "recall", "keyword": "费用"})
    assert result["model_calls"] == 0


def test_bad_or_expensive_clue_cannot_propose_writes_and_no_expansion_on_job_trigger(rig):
    rig.app.set_recall(ROOM, mode="always")
    result = question(
        rig,
        "q",
        "查下旧记录",
        {"action": "recall", "keyword": "旧记录"},
        {"terms": ["别群"], "action": "create"},
    )
    assert len(rig.model.calls) == 1 and not rig.app.jobs(ROOM, ALICE)
    assert "别群" not in str(result) + deliver(rig).text
    question(rig, "job", MONTHLY, MONTH)
    deliver(rig)
    job, = rig.app.jobs(ROOM, ALICE)
    rig.now[0] = job.next_at
    assert rig.app.register_due() == 1
    assert rig.app.work_one() is None
    assert "发月报" in deliver(rig).text and len(rig.model.calls) == 1


@pytest.mark.parametrize("change", [{"mode":"other"}, {"mode":"always","timeout_ms":50000},
                                    {"mode":"always","max_daily":True}])
def test_policy_is_program_controlled(rig, change):
    with pytest.raises(Rejected):
        rig.app.set_recall(ROOM, **change)


def test_after_restart_same_reserved_attempt_never_generates_another_clue(rig):
    class Crash(BaseException):
        pass
    rig.app.set_recall(ROOM, mode="always")
    def interrupted():
        raise Crash()

    rig.app.backfill(ROOM, [Message("old", "member", "旧话题讨论过了", rig.now[0] - 500)])
    bind(rig.app, ROOM, ALICE, "k", {"action": "recall", "keyword": "之前"})
    rig.model.replies = [{"terms": ["旧话题"]}, interrupted]
    run = rig.app.receive(ROOM, Message("k", ALICE, "之前讨论什么", rig.now[0], True))
    with pytest.raises(Crash):
        rig.app.work_one()
    rig.now[0] += 121_000
    rig.model.replies = [{"text": "旧话题", "refs": [1]}]
    rig.app = rig.reopen()
    assert rig.app.work_one() == run and len(rig.model.calls) == 3
    assert rig.model.calls[1]["messages"] == rig.model.calls[2]["messages"]
    assert "旧话题" in deliver(rig).text


def test_symbolic_search_asks_for_short_literal_alternatives_and_only_sends_the_question(rig):
    rig.app.backfill(ROOM,[Message("old","member","复印收费请看公告",rig.now[0]-500)])
    question(rig,"q-print","之前大家聊过把纸质材料再印一份吗？",
             {"action":"recall","keyword":"再印一份"},{"terms":["复印"]},
             {"text":"有过相关讨论。","refs":[1]})
    content = rig.model.calls[0]
    assert "字面" in content["instructions"] and "简称" in content["instructions"]
    assert json.loads(content["messages"][0]["content"])=={"request":"之前大家聊过把纸质材料再印一份吗？"}
    assert "复印收费请看公告" in deliver(rig).text
