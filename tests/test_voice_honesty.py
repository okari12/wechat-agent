"""Issue #65: voice unavailability and delivery outcomes must be reported honestly."""

from __future__ import annotations

import io
import json
import wave
from dataclasses import replace
from pathlib import Path
from typing import Any, Sequence
from unittest.mock import Mock

import pytest

from wechat_agent.config import AgentConfig
from wechat_agent.core.session import SessionRuntime
from wechat_agent.core.tools import ToolRegistry
from wechat_agent.core.voice import save as save_voice_state
from wechat_agent.memory.context import CORE_POLICY
from wechat_agent.providers.dashscope_voice import DashScopeVoice, VoiceError
from wechat_agent.storage.db import Database
from wechat_agent.tools.all import register_all_tools
from wechat_agent.types import InboundEvent, LLMResponse, ToolCall

ADMIN = "synth_admin_65"
DM_CONV = "synth_dm_65"
DM_SCOPE = f"dm:{DM_CONV}"
FORBIDDEN_SUCCESS = ("已发送语音", "已发语音", "语音已发送", "语音已送达", "发送成功", "已送达")
FAILURE_TEXT = ("失败", "未能发出", "未发出", "不可用", "无法发送语音")


class _SeqProvider:
    def __init__(self, responses: Sequence[LLMResponse] = ()) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def chat(
        self,
        *,
        instructions: str,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]] = (),
        timeout_s: float = 40.0,
        session_key: str = "",
    ) -> LLMResponse:
        self.calls.append({"instructions": instructions, "messages": list(messages), "tools": list(tools)})
        if self._responses:
            return self._responses.pop(0)
        return LLMResponse(content="好的")


def _wav(seconds: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as f:
        f.setparams((1, 2, 16000, 0, "NONE", ""))
        f.writeframes(bytes(32000 * seconds))
    return buf.getvalue()


def _make_runtime(
    tmp_path: Path,
    responses: Sequence[LLMResponse] = (),
    *,
    api_key: str = "dummy",
    voice_output: bool = True,
) -> tuple[SessionRuntime, _SeqProvider]:
    pdir = tmp_path / "personas"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "assistant.md").write_text(
        "---\nname: 测试助手\naliases: [助手]\n---\n你是测试助手。", encoding="utf-8"
    )
    cfg = AgentConfig(
        data_dir=tmp_path / "data",
        personas_dir=pdir,
        default_persona="assistant",
        admin_user_id=ADMIN,
        agent_token="fake-voice-token",
        dashscope_api_key=api_key,
        voice_output=voice_output,
        group_cooldown_s=0.0,
        burst_quiet_s=0.0,
        output_dedup_window_s=0.0,
    )
    db = Database(cfg.db_path)
    provider = _SeqProvider(responses)
    reg = ToolRegistry()
    register_all_tools(reg, config=cfg)
    rt = SessionRuntime(config=cfg, db=db, provider=provider, registry=reg)
    return rt, provider


def _voice_tool_response(text: str = "在聊天呢") -> LLMResponse:
    return LLMResponse(
        content="",
        tool_calls=(ToolCall("v1", "send_voice", {"text": text}),),
        finish_reason="tool_calls",
    )


def _event(text: str = "给我发语音", event_id: str = "vh65-1") -> InboundEvent:
    return InboundEvent(event_id, DM_CONV, False, ADMIN, "测试用户", text, raw_msg_type="文本")


def _outbound_row(rt: SessionRuntime, command_id: str) -> dict[str, Any]:
    with rt.db.read() as conn:
        row = conn.execute(
            "SELECT * FROM outbound_commands WHERE command_id=?", (command_id,)
        ).fetchone()
    assert row is not None
    return dict(row)


def _history_text(rt: SessionRuntime, scope_id: str = DM_SCOPE) -> str:
    with rt.db.read() as conn:
        norms = [dict(r) for r in conn.execute(
            "SELECT content,msg_type,outbound_command_id FROM normalized_messages "
            "WHERE scope_id=? AND is_bot=1 ORDER BY id", (scope_id,)
        ).fetchall()]
        turns = [json.loads(r["messages_json"]) for r in conn.execute(
            "SELECT messages_json FROM turns WHERE scope_id=?", (scope_id,)
        ).fetchall()]
    return json.dumps({"norm": norms, "turns": turns}, ensure_ascii=False)


def _assert_no_false_success(text: str) -> None:
    for phrase in FORBIDDEN_SUCCESS:
        assert phrase not in text, f"unexpected claim {phrase!r} in {text!r}"


@pytest.fixture
def wav_synth(monkeypatch):
    synth = Mock(return_value=_wav())
    monkeypatch.setattr(DashScopeVoice, "transcribe", Mock(return_value="在干嘛"))
    monkeypatch.setattr(DashScopeVoice, "synthesize", synth)
    return synth


def test_core_policy_owns_voice_honesty_rule() -> None:
    assert "语音" in CORE_POLICY
    assert "无法发送语音" in CORE_POLICY
    assert "不得" in CORE_POLICY and ("已发送" in CORE_POLICY or "谎称" in CORE_POLICY)


@pytest.mark.parametrize("mode", ["unconfigured", "config_off", "scope_off"])
def test_unavailable_voice_request_gives_explicit_feedback_and_no_false_claim(
    tmp_path: Path, mode: str
) -> None:
    rt, _ = _make_runtime(
        tmp_path,
        responses=[LLMResponse(content="好的，已发语音给你！")],
        api_key="" if mode == "unconfigured" else "dummy",
        voice_output=(mode != "config_off"),
    )
    if mode == "scope_off":
        save_voice_state(rt.db, f"voice:{DM_SCOPE}:output", False)
    result = rt.handle_event(_event())
    assert result.reason == "agent_replied"
    assert "send_voice" not in str(rt.provider.calls[0]["tools"])
    instructions = rt.provider.calls[0]["instructions"]
    assert "无法发送语音" in instructions and "不得" in instructions
    assert len(result.outbound_ids) == 1
    packet = rt.poll_next_outbound(0)
    assert packet is not None and packet["kind"] == "text"
    assert "无法发送语音" in packet["text"]
    _assert_no_false_success(packet["text"])
    _assert_no_false_success(result.reply_text)
    _assert_no_false_success(_history_text(rt))
    rt.db.close()


def test_synthesis_failure_reports_failure_and_keeps_text_fallback(
    tmp_path: Path, wav_synth
) -> None:
    wav_synth.side_effect = RuntimeError("synth down")
    rt, _ = _make_runtime(tmp_path, responses=[_voice_tool_response("在聊天呢")])
    result = rt.handle_event(_event())
    packet = rt.poll_next_outbound(0)
    assert packet is not None and packet["kind"] == "text"
    assert "语音合成失败" in packet["text"]
    assert "在聊天呢" in packet["text"]
    _assert_no_false_success(packet["text"])
    _assert_no_false_success(result.reply_text)
    row = _outbound_row(rt, packet["id"])
    assert row["status"] in ("pending", "inflight")
    assert row["last_error"] == "voice_synthesis_failed"
    hist = _history_text(rt)
    assert "语音合成失败" in hist
    assert "本轮已选择语音回复" not in hist
    _assert_no_false_success(hist)
    rt.db.close()


@pytest.mark.parametrize(
    "error,expected_status,expected_words",
    [
        ("network_error", "failed", ("语音发送失败", "未能发出")),
        ("voice_delivery_uncertain", "uncertain", ("语音发送状态未确认",)),
    ],
)
def test_voice_delivery_failure_and_uncertainty_are_visible_and_never_claim_success(
    tmp_path: Path, wav_synth, error: str, expected_status: str, expected_words: tuple[str, ...]
) -> None:
    rt, _ = _make_runtime(tmp_path, responses=[_voice_tool_response("在聊天呢")])
    result = rt.handle_event(_event())
    assert len(result.outbound_ids) == 1
    voice = rt.poll_next_outbound(0)
    assert voice is not None and voice["kind"] == "voice"
    path = rt.config.media_dir / json.loads(voice["mediaFile"])[0]
    assert path.exists()
    assert rt.ack_outbound(voice["id"], ok=False, error=error, attempt_id=voice["attemptId"])
    assert _outbound_row(rt, voice["id"])["status"] == expected_status
    assert not path.exists()

    notice = rt.poll_next_outbound(0)
    assert notice is not None and notice["kind"] == "text"
    assert notice["id"].startswith("voice-note-")
    assert notice["conversationId"] == DM_CONV
    assert "在聊天呢" in notice["text"]
    for word in expected_words:
        assert word in notice["text"]
    _assert_no_false_success(notice["text"])
    assert rt.poll_next_outbound(0) is None

    hist = _history_text(rt)
    assert any(word in hist for word in expected_words)
    _assert_no_false_success(hist)
    with rt.db.read() as conn:
        bot_rows = conn.execute(
            "SELECT msg_type,content FROM normalized_messages WHERE scope_id=? AND is_bot=1",
            (DM_SCOPE,),
        ).fetchall()
        assert bot_rows and all(r["msg_type"] != "voice" for r in bot_rows)
    rt.db.close()


def test_successful_voice_delivery_confirms_once_without_failure_notice(
    tmp_path: Path, wav_synth
) -> None:
    rt, _ = _make_runtime(tmp_path, responses=[_voice_tool_response("在聊天呢")])
    result = rt.handle_event(_event())
    assert len(result.outbound_ids) == 1
    voice = rt.poll_next_outbound(0)
    assert voice is not None and voice["kind"] == "voice"
    path = rt.config.media_dir / json.loads(voice["mediaFile"])[0]
    assert rt.ack_outbound(voice["id"], ok=True, attempt_id=voice["attemptId"])
    row = _outbound_row(rt, voice["id"])
    assert row["status"] == "sent"
    assert not path.exists()
    # A late duplicate/failure receipt must neither duplicate delivery nor emit a warning.
    assert rt.ack_outbound(voice["id"], ok=False, error="late_failure") is True
    assert _outbound_row(rt, voice["id"])["status"] == "sent"
    assert rt.poll_next_outbound(0) is None
    with rt.db.read() as conn:
        notices = conn.execute(
            "SELECT COUNT(*) FROM outbound_commands WHERE command_id LIKE 'voice-note-%'"
        ).fetchone()[0]
    assert notices == 0
    hist = _history_text(rt)
    assert "在聊天呢" in hist
    assert "失败" not in hist and "未确认" not in hist
    _assert_no_false_success(hist)
    rt.db.close()
