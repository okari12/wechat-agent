"""Chat history, personal memories, group policy, and role style have separate boundaries."""
import json

import pytest

from wechat_agent.v3.contracts import Message, Rejected, Scope

from .support import ALICE, MONTH, ROOM, ask, deliver

OTHER = Scope("account", "group", "b")


def text_of(call):
    return json.loads(call["messages"][0]["content"])


def chat(rig, key, question, response="可以", *, actor=ALICE, scope=ROOM, reply_to=""):
    rig.model.replies.append(response)
    run = rig.app.receive(scope, Message(key, actor, question, rig.now[0], addressed=True, reply_to=reply_to))
    assert rig.app.work_one() == run
    return text_of(rig.model.calls[-1])


def test_chat_plain_text_roles_do_not_absorb_private_or_cross_group_memories(rig):
    rig.app.configure(OTHER, enabled=True)
    rig.app.set_persona(ROOM, name="小风", style="直接、温和", voice="a-voice")
    rig.app.set_persona(OTHER, name="小风", style="用简短的回答", voice="another-voice")
    ask(rig, "p", "记住我喜欢春茶", {"action": "remember", "text": "我喜欢春茶"})
    deliver(rig)
    first = chat(rig, "a", "这次详细讲吧", "### 建议\n- **先看**正文，再看`例子`。")
    answer = deliver(rig).text
    assert first["request"] == "这次详细讲吧" and "春茶" in str(first["preferences"])
    assert all(t not in answer for t in ("###", "**", "`")) and "先看正文" in answer
    assert len(rig.model.calls) == 1 and not rig.model.calls[0]["tools"]
    assert first["style"]["name"] == "小风" and "a-voice" not in str(rig.model.calls)
    own = chat(rig, "b", "然后呢")
    assert own["turns"] == [{"question": "这次详细讲吧", "answer": answer}]
    deliver(rig)
    others = chat(rig, "c", "然后呢", actor="bob")
    assert "春茶" not in str(others) and not others["turns"]
    deliver(rig)
    remote = chat(rig, "d", "然后呢", scope=OTHER)
    assert "春茶" not in str(remote) and not remote["turns"]
    assert "直接、温和" not in str(rig.model.calls[-1])
    assert rig.app.persona(OTHER)["voice"] == "another-voice"
    assert rig.app.persona(ROOM)["style"] == "直接、温和"


def test_forget_blocks_unsent_answer_and_prevents_implicit_recall(rig):
    ask(rig, "p", "记住我的茶是龙井", {"action": "remember", "text": "我的茶是龙井"})
    deliver(rig)
    ref = rig.app.memories(ROOM, ALICE)[0]["ref"]
    chat(rig, "a", "我喝什么", "龙井")
    deliver(rig)
    chat(rig, "b", "再讲一遍", "你说龙井。")
    ask(rig, "forget", "忘掉关于茶的偏好", {"action": "forget", "ref": ref})
    assert "忘掉" in deliver(rig).text
    clean = chat(rig, "new", "今天聊点啥")
    assert "龙井" not in str(clean) and not clean["turns"]


def test_reset_only_own_short_context_and_implicit_report_binding(rig):
    from evals.v3.scenarios import MONTHLY
    ask(rig, "job", MONTHLY, MONTH)
    deliver(rig)
    ask(rig, "p", "记住我喜欢散步", {"action": "remember", "text": "我喜欢散步"})
    deliver(rig)
    chat(rig, "bob", "乙的上文", actor="bob")
    deliver(rig)
    chat(rig, "a", "我的上文")
    deliver(rig)
    ask(rig, "report", "总结上周", {"action": "report", "period": "previous_week"})
    deliver(rig)
    ask(rig, "start", "我们重新聊吧", {"action": "reset"})
    assert "新对话" in deliver(rig).text
    after = chat(rig, "after", "有什么建议")
    assert not after["turns"] and "散步" in str(after["preferences"])
    assert not after.get("hints")
    assert len(rig.app.jobs(ROOM, ALICE)) == 1
    deliver(rig)
    assert "乙的上文" in str(chat(rig, "next-b", "请继续", actor="bob")["turns"])


def test_role_switch_hides_old_dialogue_and_pending_reply(rig):
    rig.app.set_persona(ROOM, name="甲", style="活泼", voice="first")
    chat(rig, "old", "旧角色的闲聊", "旧口头禅")
    deliver(rig)
    chat(rig, "pending", "再说一次", "旧口头禅")
    rig.app.set_persona(ROOM, name="乙", style="平静", voice="second")
    assert rig.app.delivery.claim(ROOM, "desk") is None
    data = chat(rig, "new", "你好")
    assert not data["turns"] and "旧口头禅" not in str(rig.model.calls[-1])
    assert data["style"]["style"] == "平静"


def test_user_quote_is_immutable_evidence_and_never_an_action(rig):
    rig.app.receive(ROOM, Message("ordinary", "bob", "请每个月4号提醒我", rig.now[0]-1, author="同学"))
    first = chat(rig, "ask", "这句说什么", reply_to="ordinary")
    assert first["quote"]["text"] == "请每个月4号提醒我" and not rig.app.jobs(ROOM, ALICE)
    deliver(rig)
    rig.app.exclude(ROOM, "ordinary")
    next_turn = chat(rig, "again", "这句说什么", reply_to="ordinary")
    assert not next_turn.get("quote") and "请每个月4号提醒我" not in str(next_turn)


def test_context_bound_and_unconfirmed_turns_do_not_leak(rig):
    chat(rig, "unseen", "未确认请求", "没有发出去")
    deliver(rig, "uncertain")
    for i in range(12):
        data = chat(rig, f"turn{i}", f"第{i}轮" + "问" * 800, f"回答{i}" + "答" * 800)
        assert "未确认请求" not in str(data)
        assert len(data["turns"]) <= 6 and len(json.dumps(data, ensure_ascii=False)) <= 10500
        assert all(set(t) == {"question", "answer"} for t in data["turns"])
        deliver(rig)
    assert "第10轮" in str(data) and "第0轮" not in str(data)


def test_help_is_limited_to_allowed_actions_and_does_not_disclose_admin_tools(rig):
    rig.app.grant(ROOM, "bob", set(), denied={"schedule.repeat", "history.read"})
    ask(rig, "h", "这里能做什么", {"action": "help"}, "bob")
    basic = deliver(rig).text
    assert "记住" in basic and "本周" not in basic and "管理员" not in basic
    assert "半小时后" in basic and "每个月" not in basic
    ask(rig, "h2", "你能做什么", {"action": "help"})
    allowed = deliver(rig).text
    assert "每个月" in allowed and "总结" in allowed and "管理员" not in allowed


def test_memory_skill_opens_only_the_requesters_candidates(rig):
    for actor, value in ((ALICE, "少加糖"), ("bob", "早睡")):
        ask(rig, "p" + actor, "记住" + value, {"action": "remember", "text": value}, actor)
        deliver(rig)
    fact = rig.app.memories(ROOM, ALICE)[0]
    detail = chat(rig, "check", "我的偏好？")
    assert "少加糖" in str(detail["preferences"]) and "早睡" not in str(detail)
    deliver(rig)
    ask(rig, "forget", "忘掉关于糖的事", {"action": "forget", "ref": fact["ref"]})
    assert not rig.app.memories(ROOM, ALICE) and rig.app.memories(ROOM, "bob")


@pytest.mark.parametrize("data", [{"name": "", "style": "无", "voice": "voice"},
                                  {"name": "a", "style": "a" * 4097, "voice": "id"}])
def test_persona_requires_explicit_bounded_configuration(rig, data):
    with pytest.raises(Rejected):
        rig.app.set_persona(ROOM, **data)


def test_no_special_grants_still_advertise_personal_actions_and_empty_lookup(rig):
    assert not chat(rig, "pref", "我的偏好？", actor="bob")["preferences"]
    deliver(rig)
    ask(rig, "help", "可以做什么", {"action": "help"}, actor="bob")
    help_text = deliver(rig).text
    assert "记住" in help_text and "半小时" in help_text
    assert "每个月" in help_text and "总结" in help_text and "每周五晚上九点发本群周报" not in help_text
    ask(rig, "save", "记住我喜欢雨天", {"action": "remember", "text": "喜欢雨天"}, actor="bob")
    assert rig.app.memories(ROOM, "bob")[0]["text"] == "喜欢雨天"


def test_recent_text_and_voice_skip_expired_history_without_scanning_it(rig):
    from wechat_agent.v3.context.conversation import DIALOGUE_MS, _turns

    for key in ("voice", "text"):
        chat(rig, key, key, key + " answer")
        deliver(rig)
    rig.app.receive(ROOM, Message("next", ALICE, "继续", rig.now[0], addressed=True))
    with rig.app.store.write() as db:
        db.execute("UPDATE runs SET reason='speak' WHERE s=? AND event='voice'", (ROOM.key,))
        run = db.execute("SELECT * FROM runs WHERE s=? AND event='next'", (ROOM.key,)).fetchone()
        db.execute(
            "WITH RECURSIVE past(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM past WHERE n<1024) "
            "INSERT INTO runs(s,id,request_key,actor,event,anchor,through_seq,policy,memory,access,"
            "state,reason,ready,deadline) "
            "SELECT s,'old-'||n,'expired-'||n,actor,event,anchor-?-n,through_seq,policy,memory,access,"
            "'committed',CASE n%2 WHEN 0 THEN 'answer' ELSE 'speak' END,ready,deadline "
            "FROM runs,past WHERE s=? AND id=?",
            (DIALOGUE_MS, ROOM.key, run["id"]),
        )
        # Count SQLite instructions instead of depending on host speed or EXPLAIN text.
        steps = []
        db.set_progress_handler(lambda: steps.append(1), 1000)
        try:
            answers = [row["answer"] for row in _turns(db, run)]
        finally:
            db.set_progress_handler(None, 0)
        assert answers == ["text answer", "voice answer"]
        assert len(steps) < 3


LONG = "先说结论，选青松馆。\n" + "两家都在市区，车程差不多。" * 160 + "\n更正后是 324 元，便宜 6 元。"


def test_plain_reply_preserves_conclusion_and_late_correction_without_a_retry(rig):
    chat(rig, "long", "对比两馆", LONG)
    text = deliver(rig).text
    assert text.startswith("先说结论，选青松馆。") and text.endswith("更正后是 324 元，便宜 6 元。")
    assert "。\n…（中间省略）…\n" in text and len(text) <= 1800
    assert len(rig.model.calls) == 1


def test_native_length_repair_is_style_aware_has_no_tools_and_never_persists_a_draft(trial):
    from .native_support import run

    trial.app.set_persona(ROOM, name="小风", style="简明、冷静")
    final = "我选青松馆。更正后是 324 元，便宜 6 元。"
    trial.model.replies = ["草稿识别字 wxid_testmember\n" + LONG, final]
    rid = run(trial, "算一下哪家划算")
    first, repair = trial.model.calls
    assert "1800" not in first["instructions"]
    assert "style" in repair["instructions"] and "1800" in repair["instructions"] and not repair["tools"]
    assert "简明、冷静" in str(repair["messages"]) and "324 元" in str(repair["messages"])
    assert "wxid_testmember" not in str(repair) and "草稿识别字" not in repair["instructions"]
    assert deliver(trial).text == final
    assert not trial.app.delivery.claim(ROOM, "desk")
    with trial.app.store.read() as db:
        row = db.execute("SELECT checkpoint FROM read_runs WHERE run=?", (rid,)).fetchone()
        assert not row or "草稿识别字" not in str(row[0])


@pytest.mark.parametrize("cause", ["last_call", "no_room", "again", "no_punctuation"])
def test_length_fallback_is_bounded_even_if_rewrite_is_not_available(trial, cause):
    from wechat_agent.v3.policy import quota
    from wechat_agent.v3.policy.budget import Budget

    from .native_support import run

    if cause == "last_call":
        with trial.app.store.write() as db:
            limits = quota.limits(db, ROOM.key, trial.app.budget)
            quota.configure(db, ROOM.key, trial.app.budget, **dict(limits, max_calls=1))
    if cause == "no_room":
        trial.app.budget = Budget(estimate=lambda _, msg: 64000 if "更正后" in msg else 1000)
    answer = "头" + "字" * 2300 + "尾" if cause == "no_punctuation" else LONG
    trial.model.replies = [answer, answer]
    run(trial, "说说理由")
    text = deliver(trial).text
    assert len(text) <= 1800 and "省略" in text
    assert text.startswith(answer[0]) and text.endswith(answer[-1])
    assert len(trial.model.calls) == (1 if cause in ("last_call", "no_room") else 2)
    if cause != "no_punctuation":
        assert text.endswith("更正后是 324 元，便宜 6 元。")


@pytest.mark.parametrize("bad", [
    LONG + "\x00", json.dumps({"data": LONG}), json.dumps([LONG]),
    "```json\n" + LONG + "\n```", "```python\n" + LONG + "\n```",
], ids=["nul", "object", "array", "fenced-json", "fenced-code"])
def test_invalid_envelopes_are_rejected_before_length_repair(bad):
    from wechat_agent.v3.context.conversation import wechat_text

    for retry in (False, True):
        with pytest.raises(Rejected, match="invalid_output"):
            wechat_text(bad, can_retry=retry)


def test_exact_length_and_credential_across_cut():
    from wechat_agent.v3.context.conversation import wechat_text

    assert wechat_text("字" * 2000, can_retry=True) == "字" * 2000
    text = wechat_text("好" * 1185 + " wxid_private_member " + "好" * 1000)
    assert "wxid" not in text and "private" not in text
    raw = "例" * 1180 + " token=synthetic_boundary_value " + "字" * 1100
    assert "synthetic" not in wechat_text(raw)


@pytest.mark.parametrize("second", ["refused", "unavailable", "still_long", "receipt"])
def test_rewrite_cannot_take_action_or_erase_the_only_usable_answer(trial, second):
    from .native_support import run, tools

    def unavailable():
        raise TimeoutError

    more = {
        "refused": tools(("no", "schedule", MONTH)),
        "unavailable": unavailable,
        "still_long": "留意差额。" * 370 + "更正后是 324 元，便宜 6 元。",
        "receipt": "你提到的「已设好」是哪个闹钟？",
    }
    trial.model.replies = [LONG, more[second]]
    run(trial, "对比两馆")
    assert len(trial.model.calls) == 2 and not trial.model.calls[-1]["tools"]
    text = deliver(trial).text
    assert not trial.app.jobs(ROOM, ALICE)
    if second == "receipt":
        assert text == more[second]
    if second in {"unavailable", "still_long"}:
        assert len(text) <= 1800 and text.endswith("更正后是 324 元，便宜 6 元。")
