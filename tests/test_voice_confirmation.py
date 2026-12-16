"""Explicit voice requests must have one verifiable outcome even when the model guesses."""
from dataclasses import replace
import json

import pytest

from test_voice_session import message, rt, voice_call, wav
from wechat_agent.core.voice import save, voice_allowed
from wechat_agent.providers.dashscope_voice import DashScopeVoice, VoiceError
from wechat_agent.types import LLMResponse, ToolCall


def ask(**kwargs):
    return replace(message(raw_msg_type="文本", text="给我发条语音", voice_b64=""), **kwargs)


def history(rt):
    with rt.db.read() as conn:
        turn = conn.execute("SELECT messages_json FROM turns WHERE turn_id='turn-a'").fetchone()
        return json.loads(turn[0])


def voice_status(rt):
    return next(json.loads(m["content"])["data"]["delivery_status"]
                for m in history(rt) if m["role"] == "tool")


@pytest.mark.parametrize("blocked", ["key", "global", "scope", "muted"])
@pytest.mark.parametrize("claim", ["我已经把语音发给你了！", "已发语音，记得听。", "语音已送达。"])
def test_unavailable_never_confirms_success(rt, blocked, claim):
    if blocked == "key":
        rt.speech.config = replace(rt.config, dashscope_api_key="")
    if blocked == "global":
        rt.speech.config = replace(rt.config, voice_output=False)
    if blocked == "scope":
        save(rt.db, "voice:dm:admin:output", False)
    if blocked == "muted":
        voice_allowed(rt.db, "dm:admin", "admin", "先别发语音", rt.db.now())
    rt.provider.chat.return_value = LLMResponse(content=claim)
    result = rt.handle_event(ask())
    item = rt.poll_next_outbound(0)
    assert item["kind"] == "text" and item["text"] == result.reply_text
    assert "无法发送语音" in item["text"] and claim not in item["text"]
    assert history(rt)[-1]["content"] == item["text"]
    assert "send_voice" not in str(rt.provider.chat.call_args.kwargs["tools"])
    assert "无法发送语音" in rt.provider.chat.call_args.kwargs["instructions"]
    assert rt.poll_next_outbound(0) is None
    DashScopeVoice.synthesize.assert_not_called()


@pytest.mark.parametrize("when", ["model", "tts"])
def test_changed_voice_policy_before_publish(rt, when):
    def disable():
        save(rt.db, "voice:dm:admin:output", False)

    def respond(**kw):
        if when == "model":
            disable()
        return voice_call()

    def synth(*args, **kw):
        if when == "tts":
            disable()
        return wav()

    rt.provider.chat.side_effect = respond
    DashScopeVoice.synthesize.side_effect = synth
    result = rt.handle_event(ask())
    item = rt.poll_next_outbound(0)
    assert item["kind"] == "text" and item["text"] == result.reply_text
    assert "无法发送语音" in item["text"] and "在聊天呢" in item["text"]
    assert voice_status(rt) == "disabled"
    assert not list(rt.config.media_dir.glob("voice_*.wav"))
    assert DashScopeVoice.synthesize.call_count == int(when == "tts")


def test_companion_and_transcript_are_honest_when_tts_fails(rt):
    rt.provider.chat.return_value = LLMResponse(tool_calls=(ToolCall("m", "send_voice", {
        "text": "今天天气真好。", "companion": "语音已发送。穿件外套吧。", "text_first": True}),))
    DashScopeVoice.synthesize.side_effect = VoiceError("private-service-failure")
    result = rt.handle_event(ask())
    assert len(result.outbound_ids) == 2
    packet, fallback = (rt.poll_next_outbound(0) for i in range(2))
    assert fallback["kind"] == "text" and packet["text"] == "穿件外套吧。"
    assert "语音合成失败" in fallback["text"] and "天气" in fallback["text"]
    assert result.reply_text == history(rt)[-1]["content"] == packet["text"] + "\n" + fallback["text"]
    assert "private-" not in result.reply_text and voice_status(rt) == "synthesis_failed"
    assert rt.poll_next_outbound(0) is None


@pytest.mark.parametrize("error,expected", [
    ("voice_delivery_uncertain", "未确认"), ("voice_failed", "未能发出"),
    ("managed_voice_before_submit", "未能发出"), ("timeout", "未确认"),
])
def test_explicit_voice_delivery_failure_is_visible_once(rt, error, expected):
    rt.provider.chat.return_value = voice_call()
    result = rt.handle_event(ask())
    assert len(result.outbound_ids) == 1 and voice_status(rt) == "pending"
    cmd = rt.poll_next_outbound(0)
    assert cmd["kind"] == "voice"
    if error == "timeout":
        with rt.db.transaction() as conn:
            conn.execute("UPDATE outbound_commands SET lease_until=1")
    else:
        for _ in range(2):
            rt.ack_outbound(cmd["id"], ok=False, error=error)
    notice = rt.poll_next_outbound(0)
    assert notice["kind"] == "text" and notice["conversationId"] == "admin"
    assert expected in notice["text"] and "已发送" not in notice["text"]
    assert "在聊天呢" in notice["text"]
    assert voice_status(rt) == ("uncertain" if expected == "未确认" else "failed")
    assert rt.poll_next_outbound(0) is None
    assert not list(rt.config.media_dir.glob("voice_*.wav"))


@pytest.mark.parametrize("late", [True, False])
def test_successful_receipt_cancels_only_unclaimed_notice(rt, late):
    rt.provider.chat.return_value = voice_call()
    rt.handle_event(ask())
    cmd = rt.poll_next_outbound(0)
    if late:
        rt.ack_outbound(cmd["id"], ok=False, error="voice_delivery_uncertain")
    for _ in range(2):
        rt.ack_outbound(cmd["id"], ok=True)
    rt.ack_outbound(cmd["id"], ok=False, error="voice_failed")
    assert voice_status(rt) == "sent"
    assert rt.poll_next_outbound(0) is None


def test_no_failure_notice_in_disabled_group(rt):
    room = "voice-test@chatroom"
    rt.set_group_enabled(room, True)
    rt.provider.chat.return_value = voice_call()
    rt.handle_event(ask(conversation_id=room, is_group=True, sender_id="member", mentioned=True))
    cmd = rt.poll_next_outbound(0)
    assert cmd["kind"] == "voice"
    rt.set_group_enabled(room, False)
    rt.ack_outbound(cmd["id"], ok=False, error="voice_failed")
    assert rt.poll_next_outbound(0) is None


def test_duration_limit_ignores_quoted_requests(rt):
    rt.provider.chat.return_value = voice_call()
    DashScopeVoice.synthesize.return_value = wav(16)
    rt.handle_event(ask(text="给我发条语音[引用 请发长语音]"))
    packet = rt.poll_next_outbound(0)
    assert packet["kind"] == "text" and "语音合成失败" in packet["text"]


def test_delayed_success_after_restart_changes_only_that_turn_and_cancels_warning(rt):
    from test_diagnostics import install
    from wechat_agent.core.delivery import DeliveryQueue

    stream, reader = install(rt)
    rt.provider.chat.return_value = voice_call()
    rt.handle_event(ask())
    voice = rt.poll_next_outbound(0)
    rt.ack_outbound(voice["id"], ok=False, error="voice_delivery_uncertain")
    assert stream.flush()
    assert not reader.recent("dm:admin")[0]["incomplete"]
    rt.delivery = DeliveryQueue(rt.db, rt.config, rt.speech)
    rt.delivery.telemetry = stream
    rt.ack_outbound(voice["id"], ok=True)
    stream.close()
    row = reader.recent("dm:admin")[0]
    assert row["status"] == "sent" and row["confirmed"] == 1 and not row["incomplete"]
    assert rt.poll_next_outbound(0) is None
    assert voice_status(rt) == "sent"
    with rt.db.read() as c:
        saved = c.execute("SELECT msg_type,content FROM normalized_messages WHERE outbound_command_id=?",
                          (voice["id"],)).fetchone()
        assert tuple(saved) == ("voice", "在聊天呢")


@pytest.mark.parametrize("leased", [False, True])
def test_group_turned_off_after_warning_was_queued(rt, leased):
    room = "test-notice@chatroom"
    rt.set_group_enabled(room, True)
    rt.provider.chat.return_value = voice_call()
    rt.handle_event(ask(conversation_id=room, is_group=True, sender_id="member", mentioned=True))
    cmd = rt.poll_next_outbound(0)
    rt.ack_outbound(cmd["id"], ok=False, error="voice_failed")
    if leased:
        note = rt.poll_next_outbound(0, instance_id="desktop")
    rt.set_group_enabled(room, False)
    if leased:
        assert not rt.begin_outbound(note["id"], note["attemptId"], "desktop")
    assert rt.poll_next_outbound(0, instance_id="desktop") is None
    with rt.db.read() as c:
        assert c.execute("SELECT status FROM outbound_commands WHERE kind='text'").fetchone()[0] == "cancelled"


def test_no_prior_voice_status_in_any_agent_tool_history(rt):
    rt.provider.chat.return_value = LLMResponse(tool_calls=(ToolCall("m", "send_voice", {
        "text": "我已经把语音发给你了！这是答案。", "companion": "语音已送达。穿件外套吧。"}),))
    result = rt.handle_event(ask())
    assert result.reply_text == "这是答案。\n穿件外套吧。"
    assert "送达" not in str(history(rt)) and "发给你了" not in str(history(rt))
    assert DashScopeVoice.synthesize.call_args.args[0] == "这是答案。"


@pytest.mark.parametrize("prompt", ["能不能发条20秒的语音", "给我来段长一点的语音", "请发一段语音"])
def test_direct_request_even_without_default_voice(rt, prompt):
    rt.speech.config = replace(rt.config, voice_output=False)
    rt.provider.chat.return_value = LLMResponse(content="我已经发过去了！")
    rt.handle_event(ask(text=prompt))
    item = rt.poll_next_outbound(0)
    assert "无法发送语音" in item["text"] and "发过去" not in item["text"]


def test_voice_announcement_suppression_leaves_unrelated_content(rt):
    rt.provider.chat.return_value = LLMResponse(tool_calls=(ToolCall("m", "send_voice", {
        "text": "语音已发送。我收到你的语音了。", "companion": "你已发出的邮件可以在发件箱查看。"}),))
    rt.handle_event(ask())
    packet = rt.poll_next_outbound(0)
    assert packet["kind"] == "voice" and packet["text"] == "我收到你的语音了。"
    assert rt.poll_next_outbound(0)["text"] == "你已发出的邮件可以在发件箱查看。"


@pytest.mark.parametrize("leased", [False, True])
def test_stop_queued_group_audio_before_submit(rt, leased):
    room = "test-queued@chatroom"
    rt.set_group_enabled(room, True)
    rt.provider.chat.return_value = voice_call()
    rt.handle_event(ask(conversation_id=room, is_group=True, sender_id="member", mentioned=True))
    if leased:
        voice = rt.poll_next_outbound(0, instance_id="desktop")
    assert list(rt.config.media_dir.glob("voice_*.wav"))
    rt.set_group_enabled(room, False)
    if leased:
        assert not rt.begin_outbound(voice["id"], voice["attemptId"], "desktop")
    assert rt.poll_next_outbound(0, instance_id="desktop") is None
    assert not list(rt.config.media_dir.glob("voice_*.wav"))
