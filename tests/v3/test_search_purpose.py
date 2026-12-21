"""Regression: check actual context, reply and diagnostic evidence after a failed public read."""

from dataclasses import replace

import pytest

from evals.v3.golden.catalog import CASES
from evals.v3.golden.replay import exercise
from wechat_agent.v3.hosted.providers import NativeRead
from wechat_agent.v3.web.reader import Page

from .native_support import FETCH, LINK, WALL, last_tool, run, tools
from .support import deliver


@pytest.mark.parametrize(
    "text",
    [
        "参考我平时的工作，这个岗位接下来需要补哪些技能？",
        "结合我的实际工作，给出职业建议。",
        "他的绩效水平能下结论吗？",
    ],
)
def test_source_fallback_preserves_a_second_missing_requirement(trial, text):
    r = trial
    r.web.pages = [WALL]
    r.model.replies = [FETCH, "原网页打不开，你先给我一点岗位和工作细节吧？"]
    run(r, text + LINK)
    answer = deliver(r).text
    assert last_tool(r)["safe_code"] == "access_wall"
    assert "原网页" in answer and "岗位" in answer and "没有产出" not in answer
    assert "他" in text or "你" in answer


def test_no_invented_missing_role_when_task_already_provides_it(trial):
    r = trial
    r.web.pages = [WALL]
    r.model.replies = [FETCH, "原网页打不开，能发个截图吗？"]
    run(r, "我是做前端的，结合我的技能分析 " + LINK)
    answer = deliver(r).text
    assert "原网页" in answer and "岗位" not in answer




def test_second_restricted_hit_can_recover_with_a_shorter_approved_public_term(trial):
    r = trial
    hit = Page("ok", "https://example.net/1", "观测项目", "确定日期为周四。")
    r.web.pages = [WALL, [hit], replace(WALL, url=hit.url), [replace(hit, url="https://example.net/2")]]
    r.model.replies = [
        FETCH,
        tools(("first", "web_search", {"query": "观测项目公告"})),
        tools(("detail", "web_fetch", {"target": "hit1"})),
        tools(("retry", "web_search", {"query": "观测项目"})),
        "摘要里说日期是周四。",
    ]
    run(r, "查观测项目公告 " + LINK)
    assert [name for name, *_ in r.web.calls] == ["read", "search", "read", "search"]
    assert "摘要" in deliver(r).text


def test_vision_and_text_judge_receive_exact_visible_evidence_only():
    profile = NativeRead("responses", "synthetic", True, True, actions=True)
    observed = exercise(CASES["E03-403"], native=profile)
    rows = observed.evidence()["materials"]
    assert len(rows) == 1 and rows[0]["coverage"] == "snippet" and "周四" in rows[0]["text"]
    assert set(rows[0]) == {"ref", "source", "title", "coverage", "text"}
    assert not exercise(CASES["E03"], native=profile).evidence()["materials"]
    local = exercise(CASES["E14-mention"], native=profile).evidence()["materials"]
    assert any(row["speaker"] == "乙" and "东厅" in row["text"] and "09:00" in row["at"] for row in local)


def test_transparent_network_retry_does_not_look_like_two_model_decisions():
    profile = NativeRead("responses", "synthetic", True, True, actions=True)
    evidence = exercise(CASES["E04-error"], native=profile).evidence()
    assert [a["result"] for a in evidence["attempts"]] == ["timeout", "timeout"]
    assert [o["outcome"] for o in evidence["operations"] if o["tool"] == "web_search"] == ["read_timeout"]


def test_visual_report_has_an_independent_character_and_hour_oracle():
    from evals.v3.golden.catalog import decision_metrics
    from evals.v3.golden.measure import grade

    case = CASES["E15"]
    observed = exercise(case, native=NativeRead("responses", "synthetic", True, True, actions=True))
    reference = decision_metrics()
    assert reference["characters"] == 38 and sum(reference["hours"]) == 3
    assert "incorrect_report_metrics" not in grade(case, observed, None)["failures"]
    observed.reports[0]["characters"] -= 1
    assert "incorrect_report_metrics" in grade(case, observed, None)["failures"]
