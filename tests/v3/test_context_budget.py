"""Conservative per-request context fitting and durable per-turn reservations."""
import json

import pytest

from wechat_agent.v3.contracts import Message, Rejected
from wechat_agent.v3.policy.budget import Budget

from .support import ALICE, ROOM, deliver, failed_delivery


def test_question_quote_and_whole_pairs_survive_or_fail_together():
    data = {"request": "这句话是什么意思？末尾限定不得改动", "quote": {"text": "引用" * 120},
            "preferences": ["简短"], "group_notes": ["每周例会"],
            "turns": [{"question": "历史" * 170, "answer": str(i) + "上文" * 175} for i in range(6)]}
    limits = Budget(window=5500, reserve=800)
    payload, units = limits.fit("answer", "指令", data)
    retained = json.loads(payload)
    assert 0 < len(retained["turns"]) < 6
    assert retained["turns"] == data["turns"][-len(retained["turns"]):]
    assert retained["request"] == data["request"] and retained["quote"] == data["quote"]
    assert units + 800 <= 5500 and len(data["turns"]) == 6
    with pytest.raises(Rejected, match="input_budget"):
        limits.fit("answer", "很长" * 800, data)


def test_independent_scene_and_model_limits_do_not_trust_broken_token_counts():
    estimate = lambda instructions, payload: 3
    budget = Budget(estimate=estimate)
    assert budget.fit("intent", "system", {"request": "测试"})[1] == 3
    with pytest.raises(Rejected, match="input_budget"):
        budget.fit("intent", "system", {"request": "字" * 20100})
    for n in (False, -1, None, "5"):
        with pytest.raises(Rejected, match="input_budget"):
            Budget(estimate=lambda i, p, count=n: count).fit("answer", "", {})


def test_one_request_budget_prevents_reusing_a_partly_charged_turn(trial):
    from .native_support import tools

    rig = trial
    rig.app.budget = Budget(window=4096, reserve=512, per_turn=2000, estimate=lambda i, p: 1120)
    rig.model.replies = [tools(("recall", "recall", {"query": "天气"})), "不应调用第二次"]
    run = rig.app.receive(ROOM, Message("a", ALICE, "说点什么", rig.now[0], True))
    assert rig.app.work_one() == run
    failed_delivery(rig, "turn_budget", "model_limit")
    assert len(rig.model.calls) == 1
    assert rig.app.status(ROOM, ALICE, run)["model_calls"] == 1
    with rig.reopen().store.read() as db:
        assert db.execute("SELECT reserved FROM run_budget WHERE run=?", (run,)).fetchone()[0] == 1632


def test_same_length_dialogues_100_and_1000_rounds_have_constant_input(rig):
    lengths = []
    for i in range(1000):
        rig.model.replies.extend(["一条等长回复" * 20])
        run = rig.app.receive(ROOM, Message(str(i), ALICE, "给个例子" * 20, rig.now[0], True))
        assert rig.app.work_one() == run
        deliver(rig)
        if i in (99, 999):
            requests = rig.model.calls[-2:]
            lengths.append([len(c["messages"][0]["content"]) + len(c["instructions"]) for c in requests])
        rig.model.calls.clear()
    assert lengths[0] == lengths[1] and max(lengths[1]) < 10500
