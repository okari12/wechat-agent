"""Conservative per-request context fitting and durable per-turn reservations."""
import json
from dataclasses import replace
from itertools import pairwise

import pytest

from wechat_agent.v3.contracts import Message, Rejected
from wechat_agent.v3.policy.budget import Budget

from .support import ALICE, ROOM, deliver, failed_delivery


def test_question_quote_and_whole_pairs_survive_or_fail_together():
    data = {"request": "这句话是什么意思？末尾限定不得改动", "quote": {"text": "引用" * 120},
            "preferences": ["简短"], "group_notes": ["每周例会"],
            "turns": [{"question": "历史" * 170, "answer": str(i) + "上文" * 175} for i in range(6)]}
    limits = Budget(window=3500, reserve=800)
    payload, units = limits.fit("answer", "指令", data)
    retained = json.loads(payload)
    assert 0 < len(retained["turns"]) < 6
    assert retained["turns"] == data["turns"][-len(retained["turns"]):]
    assert retained["request"] == data["request"] and retained["quote"] == data["quote"]
    assert units + 800 <= 3500 and len(data["turns"]) == 6
    with pytest.raises(Rejected, match="input_budget"):
        limits.fit("answer", "很长" * 1500, data)


def test_independent_scene_and_model_limits_do_not_trust_broken_token_counts():
    estimate = lambda instructions, payload: 3
    budget = Budget(estimate=estimate)
    assert budget.fit("intent", "system", {"request": "测试"})[1] == 3
    with pytest.raises(Rejected, match="input_budget"):
        budget.fit("intent", "system", {"request": "字" * 20100})
    for n in (False, -1, None, "5"):
        with pytest.raises(Rejected, match="input_budget"):
            Budget(estimate=lambda i, p, count=n: count).fit("answer", "", {})


def test_unknown_usage_keeps_its_reservation_and_blocks_a_call_that_wont_fit(trial):
    from .native_support import tools

    rig = trial
    rig.app.budget = Budget(window=4096, reserve=512, per_turn=2000, estimate=lambda i, p: 1120)
    rig.model.replies = [replace(tools(("recall", "recall", {"query": "天气"})), usage_reported=False), "不应调用第二次"]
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


def test_eight_real_tool_rounds_compact_only_the_wire_and_settle_measured_tokens(trial):
    from wechat_agent.types import LLMResponse
    from wechat_agent.v3.contracts import encode
    from wechat_agent.v3.policy.budget import COMPACT_AT, COMPACT_TO

    from .native_support import ARTICLE, result, run, tools

    r = trial
    objective = "综合资料查一下松鼠在森林里的活动"
    r.web.pages = [
        [replace(ARTICLE, url=f"https://news.example.org/{i}-{n}", title=f"第{i}轮材料{n}",
                 text=f"资料{i}号第{n}份。" + "松鼠在森林中采集食物。" * 37) for n in range(4)]
        for i in range(8)
    ]
    charges = [replace(tools((f"s{i}", "web_search", {"query": f"松鼠 参考资料 {i}"})),
                       input_tokens=4900 + i * 300, output_tokens=350, cached_input_tokens=2000)
               for i in range(8)]
    charges.append(LLMResponse("松鼠在森林里收集食物。", input_tokens=6400, output_tokens=80))
    r.model.replies = list(charges)
    rid = run(r, objective)
    assert len(r.model.calls) == 9 and len(r.web.calls) == 8
    measured = [r.app.budget.size(c["instructions"], c["messages"], c["tools"]) for c in r.model.calls]
    assert max(measured) <= COMPACT_AT
    assert all(new <= COMPACT_TO for old, new in pairwise(measured) if new < old)
    # Old accounting would have killed this same task, even using the shorter transcript.
    assert sum(len(encode(c["messages"]).encode()) + len(encode(c["tools"]).encode())
               + len(c["instructions"].encode()) + 4096 for c in r.model.calls) > 160_000
    last = r.model.calls[-1]
    assert objective in last["messages"][0]["content"]
    assert result(last, "s0")["items"][0]["compacted"]
    assert all(result(last, f"s{i}")["items"][0]["ref"] for i in range(8))
    assert "松鼠" in deliver(r).text
    with r.app.store.read() as db:
        used = db.execute("SELECT reserved FROM run_budget WHERE run=?", (rid,)).fetchone()[0]
        assert used == sum(c.input_tokens + c.output_tokens for c in charges)
        original = db.execute("SELECT checkpoint FROM read_runs WHERE run=?", (rid,)).fetchone()
        if original and original[0]:
            assert len(json.loads(original[0])["observed"][0]["result"]["items"][0]["text"]) > 300


def test_one_budget_stop_for_checkpoint_another_for_tokens(trial, monkeypatch):
    from wechat_agent.v3.activity import diagnostics
    from wechat_agent.v3.execution import task

    from .native_support import ARTICLE, SEARCH, run

    monkeypatch.setattr(task, "MAX_CHECKPOINT_BYTES", 200)
    trial.web.pages = [[ARTICLE]]
    trial.model.replies = [SEARCH]
    rid = run(trial, "搜索行星 北京")
    assert trial.app.status(ROOM, ALICE, rid)["reason"] == "checkpoint_limit"
    assert diagnostics.code("checkpoint_limit") == "checkpoint_limit"
    assert diagnostics.code("turn_budget") != "checkpoint_limit"


def test_effective_hard_cap_stops_before_the_next_model_request(trial):
    from .native_support import ARTICLE, SEARCH, run

    assert Budget().per_turn == 96 * 1024
    trial.web.pages = [[ARTICLE]]
    trial.model.replies = [replace(SEARCH, input_tokens=94 * 1024, output_tokens=1024)]
    rid = run(trial, "搜索行星 北京")
    assert trial.app.status(ROOM, ALICE, rid)["reason"] == "turn_budget"
    assert len(trial.model.calls) == 1
