"""History uses a scope first, then user-visible words and names, never another room's IDs."""
import json

import pytest

from evals.v3.scenarios import MONDAY
from wechat_agent.v3.contracts import Message, Rejected, Scope
from wechat_agent.v3.scheduling.calendar import DAY, stamp

from .support import ALICE, ROOM, ask, bind, deliver, failed_delivery

OTHER = Scope("other-account", "group", ROOM.peer)
START = stamp(MONDAY)


def seed(rig, data, scope=ROOM):
    rig.app.backfill(scope, [Message(key, actor, body, at, author=name, reply_to=parent)
                             for key, actor, name, body, at, parent in data])


def test_short_keyword_filters_exact_week_and_counts_all_while_returning_five(rig):
    rig.app.configure(OTHER, enabled=True)
    rig.app.grant(OTHER, ALICE, {"history.read"})
    messages = [(f"m{i}", "author", "小夏", "提到月报" + str(i), START+i*1000, "") for i in range(12)]
    seed(rig, messages + [("before", "author", "小夏", "上上周月报", START-1, ""),
                          ("after", "author", "小夏", "本周月报", START+7*DAY, "")])
    seed(rig, [("secret", "author", "小夏", "月报别群资料", START+30000, "")], OTHER)
    rig.app.exclude(ROOM, "m11")
    run = ask(rig, "h", "上周谁提过月报", {"action": "history", "keyword": "月报", "period": "previous_week"})
    text = deliver(rig).text
    assert "命中 11 条" in text and "显示 5 条" in text and text.count("小夏") == 5
    assert "提到月报10" in text and all(w not in text for w in ("别群", "上上周", "本周", "月报11", "author"))
    assert not rig.model.calls and "月报" not in str(rig.app.status(ROOM, ALICE, run))


def test_exact_member_matching_groups_renamed_accounts_and_refuses_ambiguity(rig):
    seed(rig, [("a", "a-1", "旧名", "周会任务", START, ""),
               ("b", "a-1", "小夏", "周会进展", START+1, ""),
               ("c", "a-2", "小明", "周会问题", START+2, "")])
    arguments = {"action": "history", "member": "小夏", "keyword": "周会"}
    ask(rig, "h", "小夏说了什么周会的事", arguments)
    assert "命中 2 条" in deliver(rig).text
    seed(rig, [("d", "a-3", "小夏", "周会秘密", START+3, "")])
    ask(rig, "h2", "小夏说了什么周会的事", arguments)
    failed_delivery(rig, "unknown_member")


def test_stats_cover_entire_time_window_and_exclude_controls_bots_and_self(rig):
    seed(rig, [("a", "a-1", "旧名", "A", START, ""), ("b", "a-1", "新人", "B", START+1, ""),
               ("c", "b-1", "新人", "C", START+DAY, "")])
    rig.app.backfill(ROOM, [Message("i", "a-1", "[图片]", START+2, kind="image", author="新人"),
                            Message("bot", ROOM.account, "机器人", START, kind="bot"),
                            Message("sys", "system", "系统", START, kind="system"),
                            Message("cmd", "d", "/不计入", START, author="其他"),
                            Message("ask", "d", "操作", START, addressed=True)])
    ask(rig, "h", "上周谁最活跃", {"action": "stats", "period": "previous_week"})
    text = deliver(rig).text
    assert "4 条" in text and "2 人" in text and "12-07" in text and "12-13" in text
    assert text.count("新人") == 2 and "3 条" in text and "机器人" not in text


@pytest.mark.parametrize("params", [{"keyword": ""}, {"keyword": "编造"}, {"keyword": "月报", "s": "other"},
                                    {"keyword": "月报", "date": "2026-02-31"}, {"keyword": []}])
def test_untrusted_parameters_cannot_expand_archive(rig, params):
    seed(rig, [("a", "another", "作者", "月报私密材料", START, "")])
    ask(rig, "h", "查月报", {"action": "history", **params})
    assert "私密材料" not in deliver(rig).text


def test_unauthorized_member_never_gets_archive_or_prompt(rig):
    rig.app.grant(ROOM, "bob", set(), denied={"history.read"})
    seed(rig, [("a", "another", "作者", "月报私密材料", START, "")])
    ask(rig, "h", "查月报", {"action": "history", "keyword": "月报"}, "bob")
    assert "私密材料" not in deliver(rig).text
    assert not rig.model.calls


def test_profile_requires_sufficient_samples_returns_citations_and_never_creates_facts(rig):
    seed(rig, [("a", "test-person", "阿甲", "先做计划", START, "")])
    decision = {"action": "profile", "member": "阿甲", "period": "previous_week"}
    ask(rig, "p1", "看看上周阿甲的发言", decision)
    assert "不足" in deliver(rig).text and not rig.model.calls
    seed(
        rig,
        [
            ("b", "test-person", "阿甲", "周五发布", START + DAY, ""),
            ("c", "test-person", "阿甲", "测试通过", START + DAY * 3, ""),
        ],
    )
    bind(rig.app, ROOM, ALICE, "p2", decision)
    rig.model.replies.extend([{"text": "讨论了计划和发布。", "refs": [1, 2]}])
    r = rig.app.receive(ROOM, Message("p2", ALICE, "阿甲上周聊了什么", rig.now[0], True))
    assert rig.app.work_one() == r
    assert "test-person" not in str(rig.model.calls[-1])
    text = deliver(rig).text
    assert "计划和发布" in text and "12-07" in text and "3 条" in text
    assert not rig.app.memories(ROOM, "test-person") and not rig.app.memories(ROOM, ALICE, shared=True)


def test_recall_follows_only_verified_current_scope_edges_and_survives_changes(rig):
    seed(rig, [("p", "a", "甲", "导出失败，建议重装", START, ""),
               ("q", "b", "乙", "也许是目录权限", START+4000, "p"),
               ("r", "a", "甲", "改了权限还是不行", START+8000, "q"),
               ("x", "b", "乙", "最终确认是路径包含空格，换目录就好了", START+DAY, "")])
    rig.app.grant(ROOM, ALICE, {"history.read", "memory.manage"})
    rig.app.link_evidence(ROOM, ALICE, "p", "x", "verified")
    rig.app.configure(OTHER, enabled=True)
    seed(rig, [("o", "a", "旧", "跨群秘密", START+DAY, "p")], OTHER)
    with pytest.raises(Rejected):
        rig.app.link_evidence(ROOM, ALICE, "x", "o", "verified")
    with pytest.raises(Rejected):
        rig.app.link_evidence(ROOM, "bob", "p", "x", "verified")
    query = {"action": "recall", "keyword": "导出"}
    bind(rig.app, ROOM, ALICE, "h", query)
    rig.model.replies.extend([{"text": "最初建议重装，后来改为换目录。", "refs": [1, 4]}])
    rid = rig.app.receive(ROOM, Message("h", ALICE, "上次导出失败后来怎么处理的", rig.now[0], True))
    assert rig.app.work_one() == rid
    prompt = json.loads(rig.model.calls[-1]["messages"][0]["content"])
    assert "改了权限" in str(prompt) and "verified" in str(prompt) and "跨群" not in str(prompt)
    result = deliver(rig).text
    assert "换目录" in result and "12-08" in result
    rig.app.exclude(ROOM, "x")
    bind(rig.app, ROOM, ALICE, "h2", query)
    rig.model.replies.extend([{"text": "没有证据的判断", "refs": [4]}])
    rig.app.receive(ROOM, Message("h2", ALICE, "导出后来怎样了", rig.now[0], True))
    rig.app.work_one()
    assert "换目录" not in str(rig.model.calls[-1]) and "没有证据" not in deliver(rig).text


def test_profile_samples_earlier_dates_even_when_last_hour_is_busy(rig):
    seed(rig, [("old", "subject", "小白", "先做性能分析", START, "")] +
         [(f"later-{i}", "subject", "小白", f"最后一小时的讨论{i}", START+6*DAY+i, "") for i in range(99)])
    bind(rig.app, ROOM, ALICE, "x", {"action": "profile", "member": "小白", "period": "previous_week"})
    rig.model.replies.extend([{"text": "提到性能分析。", "refs": [1]}])
    rig.app.receive(ROOM, Message("x", ALICE, "看上周小白的发言", rig.now[0], True))
    rig.app.work_one()
    data = json.loads(rig.model.calls[-1]["messages"][0]["content"])
    assert len(data["evidence"]) <= 24 and "性能分析" in str(data["evidence"])
    assert "100 条" in deliver(rig).text


def test_exact_keyword_and_linked_result_survive_noisy_synonym_matches(rig):
    seed(rig, [("a", "t", "甲", "降本的结论是按量结算", START, "")] +
         [(f"x{i}", "b", "乙", f"其他费用{i}", START+DAY+i, "") for i in range(80)])
    bind(rig.app, ROOM, ALICE, "x", {"action": "recall", "keyword": "降本", "related": ["费用"]})
    rig.model.replies.extend([{"text": "按量结算。", "refs": [1]}])
    rig.app.receive(ROOM, Message("x", ALICE, "上次降本的结论呢", rig.now[0], True))
    rig.app.work_one()
    data = json.loads(rig.model.calls[-1]["messages"][0]["content"])
    assert "按量结算" in str(data["evidence"])


def test_history_follows_only_the_explicit_original_within_time_member_and_scope(rig):
    seed(rig,[("older","a-1","小夏","周会安排，十点集合",START,""),
              ("later","a-2","小云","周会改期，明天再说",START+1000,"")])
    rig.app.configure(OTHER,enabled=True)
    seed(rig,[("elsewhere","a-2","小云","周会机密",START+2000,"")],OTHER)

    def lookup(key,ref,**opts):
        bind(rig.app, ROOM, ALICE, key, {"action": "history", **opts})
        rid=rig.app.receive(ROOM,Message(key,ALICE,"查一下我引用的这条周会原话，小云说的吗？",
                                        rig.now[0],True,reply_to=ref))
        assert rig.app.work_one()==rid
        return deliver(rig).text

    hit=lookup("q1","older")
    assert "十点集合" in hit and "小夏" in hit and "12-07" in hit and "改期" not in hit
    for index, (ref, args) in enumerate(
        [
            ("older", {"member": "小云"}),
            ("older", {"period": "today"}),
            ("elsewhere", {"keyword": "周会"}),
            ("missing", {}),
        ]
    ):
        reply=lookup(f"miss{index}",ref,**args)
        assert "命中 0 条" in reply and not any(s in reply for s in ("集合","改期","机密"))
    rig.app.exclude(ROOM,"older")
    assert "命中 0 条" in lookup("gone","older",keyword="周会")
