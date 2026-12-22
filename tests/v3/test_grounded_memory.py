"""Consent, evidence spans and read purpose across real native turns and deliveries."""

import json
from dataclasses import replace

import pytest

from wechat_agent.v3.app import Message, Scope
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.knowledge import ledger

from .native_support import names, readonly_followup, result, run, tools
from .support import ALICE, ROOM, deliver

READ = tools(("lookup", "recall", {"collections": ["memory"]}))


@pytest.fixture
def book(trial):
    r = trial
    r.app.native_read = replace(r.app.native_read, actions=True)
    r.app.set_skill(ROOM, "grounded_memory", enabled=True)
    return r


# Scripted native calls, with explicit evidence from each example.
def entry(slot, value, evidence=None):
    return {"slot": slot, "value": value, "evidence": evidence or value}


SAMPLES = {
    "记住我喜欢" + obj: [entry("likes", "喜欢" + obj, "我喜欢" + obj)]
    for obj in ("喝茶", "喝红茶", "红茶", "香菜", "小蓝莓", "茶", "咖啡")
}
SAMPLES.update(
    {
        "记住我不吃花生": [entry("avoids", "不吃花生")],
        "记住我不吃辣": [entry("avoids", "不吃辣")],
        "记住我喜欢喝红茶，周末可能去爬山。": [
            entry("likes", "喜欢喝红茶", "我喜欢喝红茶"),
            entry("plan", "周末可能去爬山"),
        ],
        "记住我周末可能去爬山": [entry("plan", "周末可能去爬山")],
        "记住这个群梗：流星吃花卷": [entry("joke", "流星吃花卷")],
        "记住本群已经决定周四在北厅开会": [entry("decision", "周四在北厅开会")],
        "记住本群决定周五在北厅开会": [entry("decision", "周五在北厅开会")],
        "更正把喝红茶改为我喜欢喝绿茶": [entry("likes", "喜欢喝绿茶")],
        "更正，我不喜欢香菜": [entry("avoids", "不喜欢香菜")],
        "更正，我不喜欢茶": [entry("avoids", "不喜欢茶")],
        "更正，我希望回答详细一些": [entry("length", "详细")],
        "记住我喜欢短回复": [entry("length", "简短", "喜欢短回复")],
        "记住我喜欢简短回复": [entry("length", "简短")],
        "下次能不能先把结论给我，后面再解释？": [
            entry("order", "结论在前", "先把结论给我")
        ],
        "下次先说结论": [entry("order", "结论在前", "先说结论")],
    }
)
for message in (
    "从现在起叫我小马",
    "以后叫我小马",
    "以后叫我青竹",
    "今后，请称呼我蓝莓",
    "以后叫我小蓝",
):
    SAMPLES[message] = [entry("address", message[-2:], message)]


def scripted(r, body, op="save"):
    args = {"op": op}
    if op in ("save", "correct"):
        args["entries"] = SAMPLES[body]
    if op == "correct" or body in {
        "忘掉喝绿茶",
        "忘掉青竹",
        "忘掉爬山",
        "以后别叫我小蓝了",
        "忘掉我喜欢短回复",
    }:
        slot = {
            "忘掉爬山": "plan",
            "以后别叫我小蓝了": "address",
            "更正，我不喜欢香菜": "likes",
        }.get(body)

        def change():
            items = result(r.model.calls[-1], "lookup")["items"]
            ref = next(
                item["ref"] for item in items if not slot or item["slot"] == slot
            )
            return tools(("note", "memory", dict(args, refs=[ref])))

        return [
            tools(("lookup", "recall", {"collections": ["memory"], "slots": [slot]}))
            if slot
            else READ,
            change,
        ]
    return [tools(("note", "memory", args))]


def save(r, key, body, action="save", **kw):
    r.model.replies = [*scripted(r, body, action), "提交前的假回执"]
    rid = run(r, body, key, **kw)
    status = r.app.status(ROOM, ALICE, rid)
    answer = deliver(r).text
    assert status["reason"] == "record_memory", (status, answer)
    assert "假回执" not in answer
    return answer


def read(r, key, text, answer="只能参考已确认的信息。", actor=ALICE):
    slots = {
        "我让你叫我什么？": ["address"],
        "我希望你怎么回复？": ["length", "order"],
        "正经回答，我有什么忌口？": ["avoids"],
        "你帮我记住了哪些称呼？": ["address"],
        "你还记得我喜欢怎样的回复吗？": ["length"],
        "我之前让你记下了哪些个人喜好？": ["likes", "avoids"],
        "记住我喜欢喝什么了没": ["likes"],
        "记住我喜欢喝茶了吗": ["likes"],
        "记得我喜欢哪种饮料": ["likes"],
        "你还记得我爱喝什么吗": ["likes"],
    }
    args = {
        "collections": ["decisions" if text == "本群之前的决定是什么？" else "memory"]
    }
    if text == "我之前提过什么暂定计划？":
        args["drawer"] = "tentative"
    if text == "给我接个群梗":
        args["drawer"] = "meme"
    if text in ("按上次口味推荐", "根据我之前的口味帮我选晚餐"):
        args["slots"] = ["likes", "avoids"]
    if text in slots:
        args["slots"] = slots[text]
    r.model.replies = [tools(("lookup", "recall", args)), answer]
    rid = r.app.receive(ROOM, Message(key, actor, text, r.now[0], True))
    assert r.app.work_one() == rid
    assert not r.web.calls
    return result(r.model.calls[-1], "lookup"), deliver(r).text


def test_atomic_isolated_write_and_purpose_limited_self_lookup(book):
    r = book
    r.app.grant(ROOM, ALICE, set())
    assert "记住" in save(r, "a", "记住我喜欢喝红茶")
    own = r.app.memories(ROOM, ALICE)
    assert [(n["drawer"], n["text"]) for n in own] == [("fact", "喜欢喝红茶")]
    evidence, answer = read(r, "b", "还记得我喜欢什么？", "你喜欢喝红茶。")
    assert evidence["items"][0]["quote"] == "我喜欢喝红茶"
    assert evidence["items"][0]["ref"] != own[0]["ref"]
    assert "红茶" in answer
    evidence, answer = read(r, "c", "还记得我喜欢什么？", "你还没告诉我呢。", actor="bob")
    assert evidence["items"] == [] and "红茶" not in answer
    assert "红茶" not in str(r.model.calls[-2:])
    r.model.replies = ["你好。"]
    run(r, "你好", "d")
    assert "红茶" not in str(r.model.calls[-1])
    assert len(r.app.memories(ROOM, ALICE)) == 1
    assert deliver(r).text == "你好。"


def test_separate_spans_and_veto_never_destroy_the_sibling(book):
    r = book
    assert "3 天" in save(r, "both", "记住我喜欢喝红茶，周末可能去爬山。")
    facts, _ = read(r, "f", "记得我喜欢什么吗？")
    assert len(facts["items"]) == 1 and "爬山" not in str(facts)
    idea, answer = read(r, "p", "我之前提过什么暂定计划？", "你说过周末爬山。")
    assert len(idea["items"]) == 1 and "红茶" not in str(idea)
    assert "暂定" in answer
    save(r, "no", "忘掉爬山", "forget")
    assert [e["text"] for e in r.app.memories(ROOM, ALICE)] == ["喜欢喝红茶"]
    with r.app.store.read() as db:
        assert not db.execute(
            "SELECT excluded FROM events WHERE key='both'"
        ).fetchone()[0]
        assert not db.execute(
            "SELECT 1 FROM memory_entries WHERE drawer='tentative' AND value!=''"
        ).fetchone()
    r.app.exclude(ROOM, "both")
    assert not r.app.memories(ROOM, ALICE)


def test_meme_is_own_only_and_never_factual_or_for_attribution(book):
    r = book
    save(r, "a", "记住这个群梗：流星吃花卷")
    assert r.app.memories(ROOM, ALICE)[0]["drawer"] == "meme"
    facts, answer = read(r, "b", "我平时喜欢吃什么？", "我没找到你确认过的偏好。")
    assert facts["items"] == [] and "花卷" not in answer
    joke, answer = read(r, "c", "给我接个群梗", "流星来吃花卷了")
    assert joke["items"][0]["text"] == "流星吃花卷" and "梗" in answer
    r.model.replies = ["要评估工作表现，需要具体的例子。"]
    run(r, "结合我的工作评价我能力", "d")
    assert "花卷" not in str(r.model.calls[-1])


def test_correction_and_forgetting_erase_derivatives_but_keep_history(book):
    r = book
    save(r, "a", "记住我喜欢喝红茶")
    initial = r.app.memories(ROOM, ALICE)[0]
    assert "更新" in save(r, "b", "更正把喝红茶改为我喜欢喝绿茶", "correct")
    current = r.app.memories(ROOM, ALICE)[0]
    assert current["ref"] != initial["ref"] and current["revision"] == 2
    assert "红茶" not in str(read(r, "q", "我的喜好是什么？")[0])
    assert "忘掉" in save(r, "c", "忘掉喝绿茶", "forget")
    assert not r.app.memories(ROOM, ALICE)
    with r.app.store.read() as db:
        assert (
            db.execute(
                "SELECT count(*) FROM events WHERE key IN ('a','b') AND NOT excluded"
            ).fetchone()[0]
            == 2
        )
        assert [
            tuple(x)
            for x in db.execute(
                "SELECT value,state FROM memory_entries ORDER BY revision"
            )
        ] == [
            ("", "superseded"),
            ("", "forgotten"),
        ]


def test_order_and_length_are_typed_and_not_used_to_evaluate_people(book):
    r = book
    r.app.set_web(ROOM, enabled=False)
    save(r, "s", "下次能不能先把结论给我，后面再解释？")
    save(r, "l", "记住我喜欢短回复")
    r.model.replies = ["可以。", "再多讲一个例子。"]
    run(r, "要带伞吗？", "q")
    deliver(r)
    run(r, "再举个例子", "q2")
    context = json.loads(r.model.calls[-1]["messages"][0]["content"])
    assert context["style"]["usual_length"] == "简短"
    assert context["style"]["answer_order"] == "结论在前"
    assert "带伞" in str(context["turns"])
    assert "能不能先把结论" not in str(context)


def test_real_name_anchor_priority_and_private_nickname_not_in_prompt(book):
    r = book
    save(
        r,
        "a",
        "以后叫我小蓝",
        author="蓝团",
        group_card="蓝团",
        nickname="BlueOriginal",
    )
    r.model.replies = ["在。"]
    run(r, "在吗", "b")
    payload = json.loads(r.model.calls[-1]["messages"][0]["content"])
    assert payload["style"]["member_name"] == "蓝团"
    assert "BlueOriginal" not in str(payload) and ALICE not in str(payload)


def test_shared_decisions_need_permission_and_room_history(book):
    r = book
    body = "记住本群已经决定周四在北厅开会"
    r.model.replies = [*scripted(r, body), "无权限"]
    rid = run(r, body, "a")
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "memory_forbidden"
    assert "权限" in deliver(r).text
    r.app.grant(ROOM, ALICE, {"history.read", "memory.manage"})
    save(r, "b", body, author="阿蓝")
    assert not r.app.memories(ROOM, ALICE)
    assert r.app.memories(ROOM, ALICE, shared=True)[0]["text"] == "周四在北厅开会"
    r.app.grant(ROOM, "bob", {"history.read"})
    data, _ = read(r, "c", "本群之前的决定是什么？", actor="bob")
    assert data["category"] == "decision" and data["items"][0]["speaker"] == "阿蓝"


def test_tentative_expires_before_outbox_claim(book):
    r = book
    save(r, "a", "记住我周末可能去爬山")
    r.now[0] += ledger.PLAN_TTL - 500
    r.model.replies = [tools(("lookup", "recall", {"collections": ["memory"], "drawer": "tentative"})), "周末可能爬山。"]
    rid = run(r, "我之前提过什么暂定计划？", "q")
    assert r.app.status(ROOM, ALICE, rid)["delivery"] == ["pending"]
    r.now[0] += 501
    assert not r.app.memories(ROOM, ALICE)
    assert not r.app.delivery.claim(ROOM, "desk")


def test_retract_last_delivered_edit_and_dont_guess_after_a_different_exchange(book):
    r = book
    save(r, "a", "记住我喜欢喝茶")
    save(r, "b", "刚才开玩笑的，别当真", "retract")
    assert not r.app.memories(ROOM, ALICE)
    save(r, "c", "记住我喜欢喝茶")
    r.model.replies = ["好呀。"]
    run(r, "你好", "q")
    deliver(r)
    r.model.replies = [tools(("w", "memory", {"op": "retract"})), "未写入"]
    rid = run(r, "刚才开玩笑的，别当真", "d")
    assert r.app.status(ROOM, ALICE, rid)["reason"] in (
        "stale_fact",
        "memory_ambiguous",
    )
    assert r.app.memories(ROOM, ALICE)


@pytest.mark.parametrize(
    "body",
    [
        "记住小明喜欢编程才怪",
        "记住我爸是老大，纯属玩笑",
        "记住我喜欢红茶才怪",
        "记住我喜欢茶？",
        "记住我喜欢喝茶，大家都说他很笨",
        "记住本群决定小明能力很差",
        "记住小李人品很差",
    ],
)
def test_unauthorized_spans_do_not_sign_a_memory(book, body):
    book.model.replies = [
        tools(("w", "memory", {"op": "save", "entries": [entry("fact", body)]})),
        "没有保存。",
    ]
    run(book, body)
    assert not book.app.memories(ROOM, ALICE)


def test_forged_subject_and_drawer_are_rejected_at_staging(book):
    r = book
    r.model.replies = [
        tools(
            (
                "w",
                "memory",
                {
                    "op": "save",
                    "entries": SAMPLES["记住我喜欢红茶"],
                    "actor": "bob",
                    "drawer": "meme",
                },
            )
        )
    ]
    run(r, "记住我喜欢红茶")
    assert not r.app.memories(ROOM, ALICE)
    assert not r.app.memories(ROOM, "bob")


def test_no_copy_across_scope_or_implicit_migration(book):
    r = book
    save(r, "a", "记住我喜欢红茶")
    other = Scope("account", "group", "room2")
    r.app.configure(other, enabled=True)
    r.app.set_skill(other, "grounded_memory", enabled=True)
    assert not r.app.memories(other, ALICE)
    r.app.set_skill(ROOM, "grounded_memory", enabled=False)
    assert not r.app.memories(ROOM, ALICE)
    r.app.exclude(ROOM, "a")
    r.app.set_skill(ROOM, "grounded_memory", enabled=True)
    assert not r.app.memories(ROOM, ALICE)


def test_changing_preference_direction_matches_the_object_not_an_unrelated_avoidance(
    book,
):
    r = book
    save(r, "a", "记住我喜欢香菜")
    save(r, "b", "记住我不吃花生")
    save(r, "c", "更正，我不喜欢香菜", "correct")
    assert sorted((n["text"], n["revision"]) for n in r.app.memories(ROOM, ALICE)) == [
        ("不吃花生", 1),
        ("不喜欢香菜", 2),
    ]
    r.model.replies = [
        tools(
            (
                "c",
                "memory",
                {
                    "op": "correct",
                    "refs": ["prior1"],
                    "entries": [entry("avoids", "不喜欢咖啡")],
                },
            )
        ),
        "失败",
    ]
    rid = run(r, "更正，我不喜欢咖啡", "d")
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "stale_fact"
    assert len(r.app.memories(ROOM, ALICE)) == 2


def test_intervening_read_only_chat_breaks_deictic_retraction(book):
    r = book
    save(r, "short", "记住我喜欢短回复")
    readonly_followup(r, r.app.receive(ROOM, Message("aside", ALICE, "我中了大奖", r.now[0], False)))
    r.model.replies = [tools(("w", "memory", {"op": "retract"})), "未写入"]
    rid = run(r, "刚才开玩笑的，别当真", "clarify")
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "stale_fact"
    assert r.app.memories(ROOM, ALICE)[0]["text"] == "简短"


@pytest.mark.parametrize(
    "body",
    [
        "下次叫我一起吃饭",
        "下次叫我起床",
        "以后叫我来帮忙",
        "下次回答这个问题要多久？",
        "以后别叫我一起吃饭",
        "修改一下图片",
        "删除这条提醒",
        "下次叫我去跑步",
        "记得我喜欢什么吗？",
        "这次请先给结论",
    ],
)
def test_regular_conversation_is_not_an_unconditional_operation(book, body):
    book.model.replies = ["好的"]
    run(book, body)
    assert not book.app.memories(ROOM, ALICE) and not book.app.jobs(ROOM, ALICE)


@pytest.mark.parametrize(
    "body",
    [
        "记住，我喜欢加班纯属玩笑",
        "记住我喜欢喝茶纯属调侃",
        "记住我喜欢学习别当真",
        "记住我喜欢反讽",
    ],
)
def test_irony_is_not_a_preference(book, body):
    book.model.replies = [
        tools(("w", "memory", {"op": "save", "entries": [entry("fact", body)]})),
        "没有保存。",
    ]
    run(book, body)
    assert not book.app.memories(ROOM, ALICE)


def test_rename_and_reuse_with_date_window_and_ambiguous_without_window(book):
    from wechat_agent.v3.recollection.scope import Timeline
    from wechat_agent.v3.scheduling.calendar import DAY, display

    r = book
    for offset, who, card in (
        (0, ALICE, "冬冬"),
        (1, ALICE, "小蓝"),
        (2, "bob", "冬冬"),
    ):
        when = r.now[0] + offset * DAY
        r.now[0] = when
        r.app.receive(
            ROOM,
            Message(
                f"e{offset}",
                who,
                "北厅可以用",
                when,
                False,
                card,
                group_card=card,
                nickname="blue" if who == ALICE else "bob-nick",
            ),
        )
    with r.app.store.read() as db:
        view = Timeline(ROOM.key, ALICE, 0, 500, 0, r.now[0])
        with pytest.raises(Rejected, match="ambiguous_member"):
            view.restrict(db, {"speaker": "冬冬"})
        assert (
            view.restrict(db, {"speaker": "冬冬", "start": display(r.now[0])[:10]}).only
            == "bob"
        )
        assert (
            view.restrict(
                db, {"speaker": "冬冬", "end": display(r.now[0] - 3 * DAY)[:10]}
            ).only
            == ALICE
        )
        assert view.restrict(db, {"speaker": "Blue"}).only == ALICE


@pytest.mark.parametrize("target", ["original", "receipt"])
def test_quote_selects_owned_declaration_even_after_unrelated_speech(book, target):
    r = book
    save(r, "tea", "记住我喜欢茶")
    with r.app.store.read() as db:
        receipt = db.execute(
            "SELECT id FROM outbox WHERE state='confirmed'"
        ).fetchone()[0]
    save(r, "coffee", "记住我喜欢咖啡")
    save(
        r,
        "retract",
        "刚才开玩笑的，别当真",
        "retract",
        reply_to="tea" if target == "original" else receipt,
    )
    assert [e["text"] for e in r.app.memories(ROOM, ALICE)] == ["喜欢咖啡"]


def test_quote_cannot_authorize_someone_elses_write_or_veto(book):
    r = book
    save(r, "tea", "记住我喜欢茶")
    r.model.replies = [tools(("v", "memory", {"op": "forget"})), "失败"]
    rid = r.app.receive(
        ROOM, Message("veto", "bob", "忘掉这条", r.now[0], True, reply_to="tea")
    )
    assert r.app.work_one() == rid
    assert r.app.status(ROOM, "bob", rid)["reason"] == "stale_fact"
    assert r.app.memories(ROOM, ALICE)[0]["text"] == "喜欢茶"
    r.model.replies = [*scripted(r, "记住我喜欢红茶"), "失败"]
    run(r, "记住我喜欢红茶", "own-directive", reply_to="tea")
    assert {m["text"] for m in r.app.memories(ROOM, ALICE)} == {"喜欢茶", "喜欢红茶"}
    assert not r.app.memories(ROOM, "bob")


def test_name_veto_cannot_forget_a_different_preference_or_reappear_in_a_later_lookup(
    book,
):
    r = book
    save(r, "likes", "记住我喜欢小蓝莓")
    save(r, "name", "以后叫我小蓝")
    save(r, "reject", "以后别叫我小蓝了", "retract")
    assert [e["text"] for e in r.app.memories(ROOM, ALICE)] == ["喜欢小蓝莓"]
    with r.app.store.read() as db:
        assert not db.execute(
            "SELECT 1 FROM memory_aliases WHERE name='小蓝'"
        ).fetchone()
    data, _ = read(r, "query", "我让你叫我什么？")
    assert not data["items"]


def test_serious_word_in_front_of_a_question_does_not_select_the_reply_style_drawer(
    book,
):
    r = book
    save(r, "a", "记住我喜欢短回复")
    save(r, "b", "记住我不吃花生")
    result, _ = read(r, "c", "正经回答，我有什么忌口？")
    assert [row["text"] for row in result["items"]] == ["不吃花生"]
    result, _ = read(r, "d", "我希望你怎么回复？")
    assert [row["text"] for row in result["items"]] == ["简短"]


@pytest.mark.parametrize(
    "question",
    [
        "记住我喜欢喝什么了没",
        "记住我喜欢喝茶了吗",
        "记得我喜欢哪种饮料",
        "你还记得我爱喝什么吗",
    ],
)
def test_question_without_punctuation_can_never_sign_its_own_answer(book, question):
    r = book
    save(r, "tea", "记住我喜欢喝茶")
    save(r, "other", "下次先说结论")
    answer, _ = read(r, "check", question)
    assert [row["text"] for row in answer["items"]] == ["喜欢喝茶"]
    assert "结论在前" not in str(answer)
    assert len(r.app.memories(ROOM, ALICE)) == 2


@pytest.mark.parametrize(
    "interruption", ["other", "other_then_self", "self_then_other"]
)
def test_recent_retraction_uses_the_actual_message_interval(book, interruption):
    r = book
    save(r, "declared", "记住我喜欢喝茶")
    for actor in interruption.split("_then_"):
        rid = r.app.receive(
            ROOM,
            Message(
                "side-" + actor,
                ALICE if actor == "self" else "unrelated",
                "收到",
                r.now[0],
            ),
        )
        if rid:
            assert actor == "self"
            readonly_followup(r, rid)
    if interruption == "other":
        assert "忘掉" in save(r, "retract", "忘掉刚才记的", "forget")
        assert not r.app.memories(ROOM, ALICE)
    else:
        r.model.replies = [tools(("w", "memory", {"op": "forget"})), "未写入"]
        rid = run(r, "忘掉刚才记的", "retract")
        assert r.app.status(ROOM, ALICE, rid)["reason"] == "stale_fact"
        assert r.app.memories(ROOM, ALICE)[0]["text"] == "喜欢喝茶"


@pytest.mark.parametrize("withdraw", ["a", "b"])
def test_same_decision_has_two_independent_sources_and_costs_one_slot(book, withdraw):
    r = book
    for actor in (ALICE, "other"):
        r.app.grant(ROOM, actor, {"memory.manage", "history.read"})
    msg = "记住本群决定周五在北厅开会"
    save(r, "a", msg, author="阿蓝")
    r.model.replies = [*scripted(r, msg), "第二次确认"]
    rid = r.app.receive(ROOM, Message("b", "other", msg, r.now[0], True, author="小黄"))
    assert r.app.work_one() == rid
    assert "补充" in deliver(r).text
    assert len(r.app.memories(ROOM, ALICE, shared=True)) == 1
    data, _ = read(r, "c", "本群之前的决定是什么？")
    record = data["items"][0]
    assert (
        record["speaker"] == "小黄" and record["also_confirmed"][0]["speaker"] == "阿蓝"
    )
    r.app.exclude(ROOM, withdraw)
    data, _ = read(r, "d", "本群之前的决定是什么？")
    assert len(data["items"]) == 1
    assert data["items"][0]["speaker"] == ("小黄" if withdraw == "a" else "阿蓝")
    assert "also_confirmed" not in data["items"][0]
    with r.app.store.read() as db:
        assert (
            db.execute("SELECT count(*) FROM memory_entry_sources").fetchone()[0] == 2
        )
        assert (
            db.execute("SELECT count(*) FROM memory_episode_events").fetchone()[0] == 2
        )
        assert (
            db.execute(
                "SELECT count(*) FROM memory_entries WHERE state='active'"
            ).fetchone()[0]
            == 1
        )
    r.app.exclude(ROOM, "b" if withdraw == "a" else "a")
    assert not r.app.memories(ROOM, ALICE, shared=True)


def test_personal_edit_does_not_cancel_unrelated_read_in_backoff(book):
    from .native_support import ARTICLE, FETCH, LINK

    r = book
    r.app.grant(ROOM, "traveller", {"links.read"})
    save(r, "short", "记住我喜欢简短回复")
    r.web.pages = [
        replace(ARTICLE, status="restricted", text="", safe_code="rate_limited"),
        ARTICLE,
    ]
    r.model.replies = [FETCH]
    rid = r.app.receive(
        ROOM, Message("trip", "traveller", "读这个 " + LINK, r.now[0], True)
    )
    assert r.app.work_one() == rid and len(r.web.calls) == 1
    save(r, "long", "更正，我希望回答详细一些", "correct")
    r.now[0] += 5200
    r.model.replies = ["周五能看到行星。"]
    assert r.app.work_one() == rid and len(r.web.calls) == 2
    assert "周五" in deliver(r).text


def test_retracted_personal_style_stops_dependent_delivery_and_does_not_become_dialogue(
    book,
):
    r = book
    r.app.set_web(ROOM, enabled=False)
    save(r, "short", "记住我喜欢简短回复")
    r.model.replies = ["之前的测试回复甲"]
    run(r, "聊一聊今天", "done")
    deliver(r)
    r.model.replies = ["之前的测试回复乙"]
    stale = run(r, "聊一聊明天", "waiting")
    assert "简短" in str(r.model.calls[-1])
    r.model.replies = [*scripted(r, "更正，我希望回答详细一些", "correct"), "核对完成"]
    run(r, "更正，我希望回答详细一些", "correction")
    assert "已更新" in deliver(r).text
    assert r.app.status(ROOM, ALICE, stale)["delivery"] != ["confirmed"]
    r.model.replies = ["好"]
    run(r, "随便聊聊", "later")
    assert "之前的测试回复" not in str(r.model.calls[-1])
    assert "详细" in str(r.model.calls[-1])


@pytest.mark.parametrize("source", ["chat", "memory"])
def test_decision_and_unconfirmed_change_stay_distinct_without_personal_drawer(
    book, source
):
    from wechat_agent.v3.scheduling.calendar import DAY

    r = book
    r.app.grant(ROOM, ALICE, {"history.read", "memory.manage"})
    save(r, "allergy", "记住我不吃花生")
    save(r, "hall", "记住本群决定周五在北厅开会", author="蓝队")
    r.now[0] += 32 * DAY
    r.app.receive(
        ROOM,
        Message("proposal", "p", "要不改成南厅？还没确认。", r.now[0], author="小陈"),
    )
    r.app.receive(ROOM, Message("side", "unrelated", "我的私有提问", r.now[0], True))
    r.model.replies = ["好的"]
    r.app.work_one()
    deliver(r)
    chat = tools(("verify", "recall", {"collections": ["chat"], "query": "南厅"}))
    decision = tools(("confirmed", "recall", {"collections": ["decisions"]}))
    r.model.replies = [
        *([chat, decision] if source == "chat" else [decision, chat]),
        "原先定在北厅。小陈刚提议换南厅，还没有确认。",
    ]
    run(r, "还记得我们上个月定的北厅吗，刚才谁说换南厅？", "check")
    first, last = r.model.calls[-3], r.model.calls[-1]
    assert "recall" in names(first) and "recall" in names(last) and not r.web.calls
    assert "花生" not in str([first, last]) and "私有提问" not in str([first, last])
    assert "小陈" in str(first) and "还没确认" in str(first)
    check = result(last, "verify")
    assert [i["text"] for i in result(last, "confirmed")["items"]] == ["周五在北厅开会"]
    assert check["items"][0]["speaker"] == "小陈"
    assert "还没有确认" in deliver(r).text


@pytest.mark.parametrize(
    "request_text",
    [
        "你还记得我们上个月聊的北厅吗？",
        "还记得我们一起讨论的午饭吗",
        "昨天我们还提过谁在群里说过喜欢打球？",
        "请问你记得我们刚才说过什么吗？",
    ],
)
def test_plural_reference_does_not_read_self_facts(book, request_text):
    r = book
    save(r, "private", "记住我不吃花生")
    r.model.replies = ["聊的哪件事？"]
    run(r, request_text, "q")
    call = r.model.calls[-1]
    assert "花生" not in str(call)
    catalog = next(
        t["function"] for t in call["tools"] if t["function"]["name"] == "recall"
    )
    assert "chat" in catalog["parameters"]["properties"]["collections"]["items"]["enum"]


def test_decision_reader_can_look_up_historical_statements_without_any_saved_decision(
    book,
):
    from wechat_agent.v3.scheduling.calendar import DAY

    r = book
    r.app.receive(
        ROOM,
        Message(
            "old", "p", "提议在南厅集合，具体还没定", r.now[0] - DAY, author="小陈"
        ),
    )
    r.model.replies = [
        tools(("lookup", "recall", {"collections": ["decisions"]})),
        tools(("more", "recall", {"collections": ["chat"], "query": "南厅"})),
        "只查到小陈的提议，未确定。",
    ]
    run(r, "群里昨天确定在南厅了吗？", "who")
    assert not result(r.model.calls[-1], "lookup")["items"]
    assert result(r.model.calls[-1], "more")["items"][0]["speaker"] == "小陈"
    assert "提议" in deliver(r).text


def test_decisions_never_open_a_bypass_around_history_access(book):
    r = book
    r.app.grant(ROOM, ALICE, {"memory.manage", "history.read"})
    save(r, "decision", "记住本群决定周五在北厅开会")
    r.app.grant(ROOM, ALICE, set(), denied={"history.read"})
    r.model.calls.clear()
    r.model.replies = [
        tools(("secret", "recall", {"collections": ["decisions"]})),
        "查不到。",
    ]
    run(r, "刚才谁说我们确定在北厅开会？", "check")
    assert "周五在北厅开会" not in str(r.model.calls)
    from .support import failed_delivery
    failed_delivery(r, "permission_denied", "missing_authorization")


def test_prior_refs_are_ephemeral_and_do_not_authorize_a_stale_or_empty_edit(book):
    r = book
    save(r, "tea", "记住我喜欢茶")
    record = r.app.memories(ROOM, ALICE)[0]["ref"]
    r.model.replies = [
        tools(
            (
                "bad",
                "memory",
                {"op": "correct", "entries": SAMPLES["更正，我不喜欢茶"], "refs": []},
            )
        ),
        *scripted(r, "更正，我不喜欢茶", "correct"),
        "不应替换确认",
    ]
    run(r, "更正，我不喜欢茶", "correction")
    assert record not in str(r.model.calls)
    assert result(r.model.calls[-2], "bad")["safe_code"] == "invalid_arguments"
    assert "已更新" in deliver(r).text
    assert r.app.memories(ROOM, ALICE)[0]["text"] == "不喜欢茶"


@pytest.mark.parametrize(
    "question,expected",
    [
        ("我之前让你记下了哪些个人喜好？", ["喜欢红茶"]),
        ("你帮我记住了哪些称呼？", ["小蓝"]),
        ("你还记得我喜欢怎样的回复吗？", ["简短"]),
    ],
)
def test_request_to_list_saved_notes_resolves_only_the_requested_category(
    book, question, expected
):
    r = book
    save(r, "tea", "记住我喜欢红茶")
    save(r, "name", "以后叫我小蓝")
    save(r, "length", "记住我喜欢简短回复")
    answer, _ = read(r, "query", question)
    assert [item["text"] for item in answer["items"]] == expected


def test_connected_model_receives_only_typed_style(book):
    from .native_support import ARTICLE

    r = book
    save(
        r,
        "name",
        "以后叫我小蓝",
        author="NamePrivateSentinel",
        nickname="NamePrivateSentinel",
    )
    save(r, "length", "记住我喜欢短回复")
    r.model.calls.clear()
    r.web.pages = [[ARTICLE]]
    r.model.replies = [
        tools(("find", "web_search", {"query": "planet visibility Beijing"})),
        "周五。",
    ]
    run(r, "能看到行星吗？查公开资料。", "ask")
    data = json.loads(r.model.calls[0]["messages"][0]["content"])
    assert (
        data["style"]["usual_length"] == "简短" and "member_name" not in data["style"]
    )
    assert [c[1] for c in r.web.calls] == ["planet visibility Beijing"]
    assert "周五" in deliver(r).text
    for term in ("小蓝", "短回复", "NamePrivateSentinel"):
        assert term not in str([r.model.calls, r.web.calls])
