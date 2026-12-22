"""Chat history, personal memories, group policy, and role style have separate boundaries."""
import json

from wechat_agent.v3.contracts import Message, Scope

from .support import ALICE, ROOM, ask, deliver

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


def test_exact_length_and_credential_across_cut():
    from wechat_agent.v3.context.conversation import wechat_text

    assert wechat_text("字" * 2000, can_retry=True) == "字" * 2000
    text = wechat_text("好" * 1185 + " wxid_private_member " + "好" * 1000)
    assert "wxid" not in text and "private" not in text
    raw = "例" * 1180 + " token=synthetic_boundary_value " + "字" * 1100
    assert "synthetic" not in wechat_text(raw)
