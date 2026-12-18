"""One model call may finish a self-contained answer. Never short-circuit an action or its context."""

import json

import pytest

from wechat_agent.v3.contracts import Message

from .support import ALICE, MONTH, ROOM, ask, deliver


def inline(text):
    return {"action": "answer", "text": text}


def first(rig):
    return json.loads(rig.model.calls[0]["messages"][0]["content"])


def test_direct_answer_uses_current_style_and_only_confirmed_text_enters_next_turn(rig):
    rig.app.set_persona(ROOM, name="小岚", style="平静自然", voice="private-voice")
    rid = ask(rig, "first", "改得客气点，五点前校对", inline("### 建议\n- **请在五点前核对。**"))
    assert first(rig)["answer_style"] == {"name": "小岚", "style": "平静自然"}
    assert "private-voice" not in str(rig.model.calls)
    assert len(rig.model.calls) == 1
    assert deliver(rig).text == "建议\n· 请在五点前核对。"
    status = rig.app.status(ROOM, ALICE, rid)
    assert status["reason"] == "answer" and status["delivery"] == ["confirmed"]
    assert len([t for t in status["trace"] if t["code"] == "model_started"]) == 1
    assert not rig.app.jobs(ROOM, ALICE)
    rig.model.replies.extend([{"action": "answer"}, {"text": "麻烦五点前核对。"}])
    run = rig.app.receive(ROOM, Message("next", ALICE, "再短一点", rig.now[0], True))
    assert rig.app.work_one() == run
    intent, detail = (json.loads(r["messages"][0]["content"]) for r in rig.model.calls[-2:])
    assert "answer_style" not in intent and "建议" not in str(intent)
    assert detail["turns"][-1]["answer"] == "建议\n· 请在五点前核对。"


@pytest.mark.parametrize(
    "fault", ["history", "preference", "source", "quote", "schedule", "expanded", "photo", "long_persona"]
)
def test_direct_answer_refused_if_more_context_is_required(rig, fault):
    reply = ""
    prompt = "还有呢？"
    if fault == "history":
        ask(rig, "a", "换个说法", inline("刚刚的结果"))
        assert deliver(rig).text == "刚刚的结果"
    elif fault == "preference":
        ask(rig, "a", "记住我喜欢不加糖", {"action": "remember", "text": "我喜欢不加糖"})
        deliver(rig)
    elif fault == "quote":
        rig.app.receive(ROOM, Message("ref", ALICE, "引用正文", rig.now[0] - 1))
        reply = "ref"
    elif fault == "schedule":
        ask(rig, "a", "每个月4号提醒发月报", MONTH)
        deliver(rig)
    elif fault == "source":
        prompt = "读一下 https://reading.example/post"
    elif fault == "expanded":
        rig.model.replies.append({"action": "open_skill", "name": "memory"})
    elif fault == "photo":
        rig.model.supports_vision = True
        rig.app.grant(ROOM, ALICE, {"media.read", "history.read"})
        rig.app.set_media(ROOM, enabled=True)
        rig.app.receive(ROOM, Message("pic", ALICE, "[图片]", rig.now[0] - 100, kind="image"))
    else:
        rig.app.set_persona(ROOM, name="长角色", style="细节" * 2000)
    rig.model.calls.clear()
    rig.model.replies.append(inline("跳过了必要的上下文"))
    run = rig.app.receive(ROOM, Message("next", ALICE, prompt, rig.now[0], True, reply_to=reply))
    assert rig.app.work_one() == run
    if fault != "expanded":
        assert "answer_style" not in first(rig)
    assert "跳过了必要" not in deliver(rig).text


@pytest.mark.parametrize(
    "response", [inline(""), inline("a" * 2001), inline(["注入"]), dict(inline("执行"), trigger=MONTH["trigger"])]
)
def test_inline_output_validated_before_storing_a_decision(rig, response):
    rid = ask(rig, "bad", "看看这个", response)
    assert "执行" not in deliver(rig).text and not rig.app.jobs(ROOM, ALICE)
    with rig.app.store.read() as db:
        assert db.execute("SELECT decision FROM runs WHERE id=?", (rid,)).fetchone()[0] is None


def test_inline_answer_cannot_outlive_policy_change(rig):
    def revoke():
        rig.app.configure(ROOM, enabled=False)
        return inline("不应投递")

    run = ask(rig, "changed", "试试", revoke)
    rig.app.configure(ROOM, enabled=True)
    assert rig.app.status(ROOM, ALICE, run)["state"] == "cancelled"
    assert rig.app.delivery.claim(ROOM, "desk") is None


def test_expanding_the_dialogue_skill_also_ends_direct_answer_eligibility(rig):
    rig.model.replies.extend([{"action": "open_skill", "name": "dialogue"}, inline("擅自绕过")])
    run = rig.app.receive(ROOM, Message("later", ALICE, "问候", rig.now[0], True))
    assert rig.app.work_one() == run
    assert "answer_style" in first(rig)
    assert "answer_style" not in rig.model.calls[1]["messages"][0]["content"]
    assert "擅自绕过" not in deliver(rig).text
