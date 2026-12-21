"""Chronology, lexical relevance and uncertainty are separate dimensions."""

import pytest

from wechat_agent.v3.knowledge.signals import stage
from wechat_agent.v3.recollection.search import ranked
from wechat_agent.v3.scheduling.calendar import DAY


def test_changes_survive_late_import_and_daily_echoes():
    rows = [
        (1, 100, "灯塔确认周五开门"),
        (2, 200, "灯塔更正为周六开门"),
        (3, 120, "灯塔确定周五开门"),
    ]
    rows.extend((i, i * DAY, f"灯塔哈哈{i}") for i in range(4, 16))
    assert [m.seq for m in ranked(rows, "灯塔")[:2]] == [2, 3]
    assert ranked(rows, "灯塔哈哈8")[0].seq == 8


@pytest.mark.parametrize("text", ["尚未确定时间", "还没有最终确认", "待确认", "提议周三", "最终敲定了吗？"])
def test_no_positive_stage(text):
    assert stage(text) in ("proposal", "withdrawal")


def test_visible_reply_update_before_reactions(trial):
    from .test_grounded_topics import query, say

    say(trial, "proposal", "夏令营提议周六开营")
    say(trial, "fix", "更正，改到周日", reply_to="proposal")
    for i in range(10):
        say(trial, f"laugh{i}", f"哈哈{i}", reply_to="proposal")
    result = query(trial, "夏令营")
    assert len(result["items"]) == 10 and result["related_incomplete"]
    proposal, correction = result["items"][:2]
    assert correction["text"] == "更正，改到周日"
    assert correction["reply_to"] == proposal["ref"]


def test_proposal_alone_is_never_offered_as_a_decision(trial):
    from .support import ROOM
    from .test_grounded_topics import query, say

    trial.app.set_skill(ROOM, "grounded_memory", enabled=True)
    say(trial, "idea", "露营提议周五出发")
    result = query(trial, "露营")
    assert "不能据此宣称已经确认" in result["use"]
    assert result["items"][0]["stage"] == "proposal"


def test_contextual_overlap_is_not_an_exact_hit_even_after_refinement_and_restart(trial):
    from wechat_agent.v3.recollection.sources import Sources

    from .support import ALICE, ROOM
    from .test_grounded_topics import say

    r = trial
    r.app.set_skill(ROOM, "grounded_memory", enabled=True)
    say(r, "other", "已经确认露营出发时间是周五。")
    say(r, "reply", "我把帐篷带过去", reply_to="other")
    with r.app.store.read() as db:
        run = {
            "s": ROOM.key,
            "id": "run0",
            "actor": ALICE,
            "anchor": r.now[0],
            "revision": 1,
            "through_seq": db.execute("SELECT max(seq) FROM events").fetchone()[0],
        }
        reader = Sources(run)
        partial = reader.recall(db, {"source": "chat", "query": "露营退款名单"})
        hint = partial["items"][0]
        assert hint["relation"] == "keyword_lead" and "keyword_lead" in partial["use"]
        assert "未命中完整查询" in partial["use"]
        linked = partial["items"][1]
        assert linked["relation"] == "reply" and linked["reply_to"] == hint["ref"]
        exact = reader.recall(db, {"source": "chat", "query": "露营"})["items"][0]
        assert exact["relation"] == "match" and hint["ref"] != exact["ref"]
        restored = Sources(run)
        restored.restore(reader.dump())
        for item in (hint, exact, linked):
            deep = restored.recall(db, {"source": "chat", "ref": item["ref"]})
            original = next(i for i in deep["items"] if i["ref"] == item["ref"])
            assert original["relation"] == item["relation"]
            if original["relation"] == "keyword_lead":
                assert "keyword_lead" in deep["use"]


def test_holdout_counts_candidates_separately_from_matching_answers():
    from evals.v3.journeys.recall_benchmark import evaluate

    measures = evaluate(holdout=True)["lexical"]["measures"]
    assert set(measures) == {"paraphrase", "absent"}
    for values in measures.values():
        assert values["n"] == 48 and values["first"] <= values["found"]
        assert values["leads_only"] <= values["n"] - values["empty"]
    assert measures["absent"]["leads_only"] > 0
