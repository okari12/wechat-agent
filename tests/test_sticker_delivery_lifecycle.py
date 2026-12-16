"""Sticker anti-repeat reservation must follow delivery confirmation, not enqueue time."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

from wechat_agent.config import AgentConfig
from wechat_agent.core.session import SessionRuntime
from wechat_agent.core.tools import ToolContext, ToolRegistry
from wechat_agent.memory.service import ScopedMemory
from wechat_agent.storage.db import Database
from wechat_agent.tools.all import register_all_tools
from wechat_agent.tools.stickers import _h_send_sticker, index_sticker
from wechat_agent.types import Actor, InboundEvent, LLMResponse, Scope, ToolCall

PNG = b"\x89PNG\r\n\x1a\nfake"
GROUP = "10000000001" + "@chatroom"
ADMIN = "u_synth_admin_58"
DM_CONV = "u_synth_dm_58"
DM_SCOPE = f"dm:{DM_CONV}"
GROUP_SCOPE = f"group:{GROUP}"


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
        return LLMResponse(content="ok")


def _make_runtime(
    tmp_path: Path,
    responses: Sequence[LLMResponse] = (),
    planner_responses: Sequence[LLMResponse] = (),
) -> tuple[SessionRuntime, _SeqProvider, _SeqProvider]:
    pdir = tmp_path / "personas"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "assistant.md").write_text(
        "---\nname: 小助手\naliases: [助手]\n---\n你是测试助手。", encoding="utf-8"
    )
    cfg = AgentConfig(
        data_dir=tmp_path / "data",
        personas_dir=pdir,
        default_persona="assistant",
        admin_user_id=ADMIN,
        group_cooldown_s=0.0,
        group_hourly_cap=0,
        output_dedup_window_s=0.0,
        group_prompt_dedup_window_s=0.0,
        proactive_cooldown_s=0.0,
        ambient_probe_every_n=1,
    )
    db = Database(cfg.db_path)
    reply_prov = _SeqProvider(responses)
    planner_prov = _SeqProvider(planner_responses)
    reg = ToolRegistry()
    register_all_tools(reg, config=cfg)
    rt = SessionRuntime(
        config=cfg,
        db=db,
        provider=reply_prov,
        planner_provider=planner_prov,
        registry=reg,
    )
    rt.sync_heartbeat(startup=False, self_nick="测试助手")
    stamp = cfg.stickers_dir / "assistant" / "开心.png"
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_bytes(PNG)
    assert index_sticker(db, cfg.stickers_dir, pack="assistant", path=stamp)
    return rt, reply_prov, planner_prov


def _sticker_tool_response(call_id: str) -> LLMResponse:
    return LLMResponse(
        content="",
        tool_calls=(ToolCall(call_id=call_id, name="send_sticker", arguments={"tag": "开心"}),),
        finish_reason="tool_calls",
    )


def _usage_rows(rt: SessionRuntime, scope_id: str) -> list[dict[str, Any]]:
    with rt.db.read() as conn:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT sticker_id, scope_id, usage_count, last_used_at FROM sticker_usage WHERE scope_id = ?",
                (scope_id,),
            ).fetchall()
        ]


def _outbound_row(rt: SessionRuntime, command_id: str) -> dict[str, Any]:
    with rt.db.read() as conn:
        row = conn.execute(
            "SELECT * FROM outbound_commands WHERE command_id = ?", (command_id,)
        ).fetchone()
    assert row is not None
    return dict(row)


def _ack_ok(rt: SessionRuntime, expected_id: str) -> None:
    cmd = rt.poll_next_outbound(0)
    assert cmd is not None and cmd["id"] == expected_id
    assert rt.ack_outbound(cmd["id"], ok=True, attempt_id=cmd["attemptId"])


def _fail_delivery(rt: SessionRuntime, expected_id: str, attempts: int = 3, error: str = "network_error") -> None:
    for _ in range(attempts):
        cmd = rt.poll_next_outbound(0)
        assert cmd is not None and cmd["id"] == expected_id
        assert rt.ack_outbound(cmd["id"], ok=False, error=error, attempt_id=cmd["attemptId"])


def _ack_all_pending_ok(rt: SessionRuntime) -> None:
    while True:
        cmd = rt.poll_next_outbound(0)
        if cmd is None:
            return
        assert rt.ack_outbound(cmd["id"], ok=True, attempt_id=cmd["attemptId"])


def _send_image_id(rt: SessionRuntime, outbound_ids: Sequence[str]) -> str:
    with rt.db.read() as conn:
        rows = conn.execute(
            "SELECT command_id, kind FROM outbound_commands WHERE command_id IN (%s)"
            % ",".join("?" for _ in outbound_ids),
            tuple(outbound_ids),
        ).fetchall()
    images = [str(r["command_id"]) for r in rows if r["kind"] == "image"]
    assert len(images) == 1
    return images[0]


def _turn_summary_text(rt: SessionRuntime, scope_id: str) -> str:
    with rt.db.read() as conn:
        rows = conn.execute(
            "SELECT messages_json FROM turns WHERE scope_id = ?", (scope_id,)
        ).fetchall()
    return json.dumps([json.loads(r["messages_json"]) for r in rows], ensure_ascii=False)


def test_natural_language_final_failure_rolls_back_usage_and_history_and_allows_retry(
    tmp_path: Path,
) -> None:
    rt, _reply, _planner = _make_runtime(
        tmp_path,
        responses=[
            _sticker_tool_response("st-58-1"),
            LLMResponse(content="已发送，请查收"),
            _sticker_tool_response("st-58-2"),
            LLMResponse(content="再发一次给你"),
        ],
    )
    first = rt.handle_event(
        InboundEvent("nl58-1", DM_CONV, False, ADMIN, "admin", "发个开心表情")
    )
    assert first.reason == "agent_replied"
    assert len(first.outbound_ids) == 2

    # Before delivery confirmation, the tool result and reply must not claim success.
    assert "已发送" not in first.reply_text and "已送达" not in first.reply_text
    early_turns = _turn_summary_text(rt, DM_SCOPE)
    assert "已附带发送" not in early_turns
    assert "已发送" not in early_turns and "已送达" not in early_turns

    image_id = _send_image_id(rt, first.outbound_ids)
    text_id = next(cid for cid in first.outbound_ids if cid != image_id)
    _ack_ok(rt, text_id)
    _fail_delivery(rt, image_id, attempts=3)
    assert _outbound_row(rt, image_id)["status"] == "failed"

    # Final failure must not occupy the per-scope anti-repeat slot.
    assert _usage_rows(rt, DM_SCOPE) == []

    # Failed attempt must not remain as a successful bot history entry.
    with rt.db.read() as conn:
        bot_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT content, msg_type, media_id, media_path, media_summary "
                "FROM normalized_messages WHERE scope_id = ? AND is_bot = 1",
                (DM_SCOPE,),
            ).fetchall()
        ]
        assert bot_rows
        for row in bot_rows:
            assert "已发送" not in row["content"] and "已送达" not in row["content"]
            assert row["media_id"] == "" and row["media_path"] == ""
        assert any("失败" in row["content"] or "未发出" in row["content"] for row in bot_rows)
        turn_raw = _turn_summary_text(rt, DM_SCOPE)
        assert "已发送" not in turn_raw and "已送达" not in turn_raw
        assert "发送失败" in turn_raw or "未能发出" in turn_raw

    # Same synthetic DM can retry the same sticker after the failed delivery.
    retry = rt.handle_event(
        InboundEvent("nl58-2", DM_CONV, False, ADMIN, "admin", "再发个开心表情")
    )
    assert retry.reason == "agent_replied"
    retry_image = _send_image_id(rt, retry.outbound_ids)
    assert retry_image != image_id
    usage = _usage_rows(rt, DM_SCOPE)
    assert len(usage) == 1 and usage[0]["usage_count"] == 1
    rt.db.close()


def test_sticker_only_final_failure_rolls_back_usage_and_allows_auto_retry(tmp_path: Path) -> None:
    rt, reply_prov, planner_prov = _make_runtime(
        tmp_path,
        planner_responses=[
            LLMResponse(content='{"action":"sticker_only","reason":"冒泡","mood":"开心"}'),
            LLMResponse(content='{"action":"sticker_only","reason":"冒泡","mood":"开心"}'),
        ],
    )
    rt.set_group_enabled(GROUP, True, display_name="测试群")
    rt.handle_event(InboundEvent("so58-on", GROUP, True, ADMIN, "admin", "/冒泡 on", True))
    _ack_all_pending_ok(rt)

    first = rt.handle_event(InboundEvent("so58-1", GROUP, True, "u_synth_1", "甲", "今天真不错", False))
    assert first.reason == "sticker_only"
    assert len(first.outbound_ids) == 1
    image_id = first.outbound_ids[0]
    _fail_delivery(rt, image_id, attempts=3)
    assert _outbound_row(rt, image_id)["status"] == "failed"
    assert _usage_rows(rt, GROUP_SCOPE) == []

    with rt.db.read() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM normalized_messages WHERE scope_id = ? AND is_bot = 1 "
            "AND (msg_type = 'image' OR content LIKE '%已发送%' OR content LIKE '%已送达%')",
            (GROUP_SCOPE,),
        ).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM turns WHERE scope_id = ?", (GROUP_SCOPE,)).fetchone()[0] == 0

    # The same mood can be dispatched again automatically after the failure.
    second = rt.handle_event(InboundEvent("so58-2", GROUP, True, "u_synth_2", "乙", "确实不错", False))
    assert second.reason == "sticker_only"
    assert len(second.outbound_ids) == 1 and second.outbound_ids[0] != image_id
    assert len(planner_prov.calls) == 2
    assert reply_prov.calls == []
    usage = _usage_rows(rt, GROUP_SCOPE)
    assert len(usage) == 1 and usage[0]["usage_count"] == 1
    rt.db.close()


def test_transient_failure_then_retry_success_records_usage_once(tmp_path: Path) -> None:
    rt, _reply, _planner = _make_runtime(
        tmp_path,
        responses=[_sticker_tool_response("st-58-3"), LLMResponse(content="好耶！今天超开心！")],
    )
    res = rt.handle_event(InboundEvent("tr58-1", DM_CONV, False, ADMIN, "admin", "发个开心表情"))
    image_id = _send_image_id(rt, res.outbound_ids)
    text_id = next(cid for cid in res.outbound_ids if cid != image_id)
    _ack_ok(rt, text_id)

    # First attempt fails transiently -> still pending, reservation remains but history is not a success claim.
    _fail_delivery(rt, image_id, attempts=1)
    assert _outbound_row(rt, image_id)["status"] == "pending"
    assert len(_usage_rows(rt, DM_SCOPE)) == 1
    assert _usage_rows(rt, DM_SCOPE)[0]["usage_count"] == 1
    early_turns = _turn_summary_text(rt, DM_SCOPE)
    assert "已附带发送" not in early_turns
    assert "已发送" not in early_turns and "已送达" not in early_turns

    # Retry succeeds -> status sent, usage still recorded exactly once.
    _ack_ok(rt, image_id)
    assert _outbound_row(rt, image_id)["status"] == "sent"
    usage = _usage_rows(rt, DM_SCOPE)
    assert len(usage) == 1 and usage[0]["usage_count"] == 1

    # Duplicate late receipt must not bump usage or status.
    assert rt.ack_outbound(image_id, ok=False, error="late_failure") is True
    assert _outbound_row(rt, image_id)["status"] == "sent"
    assert _usage_rows(rt, DM_SCOPE)[0]["usage_count"] == 1
    rt.db.close()


def test_successful_send_records_once_enforces_window_and_isolates_scopes(tmp_path: Path) -> None:
    rt, _reply, _planner = _make_runtime(
        tmp_path,
        responses=[_sticker_tool_response("st-58-4"), LLMResponse(content="好耶")],
    )
    res = rt.handle_event(InboundEvent("su58-1", DM_CONV, False, ADMIN, "admin", "发个开心表情"))
    image_id = _send_image_id(rt, res.outbound_ids)
    text_id = next(cid for cid in res.outbound_ids if cid != image_id)
    _ack_ok(rt, text_id)
    _ack_ok(rt, image_id)
    assert _outbound_row(rt, image_id)["status"] == "sent"
    assert _usage_rows(rt, DM_SCOPE)[0]["usage_count"] == 1
    assert "已附带发送" not in _turn_summary_text(rt, DM_SCOPE)

    dm_scope = Scope("dm", DM_SCOPE, DM_CONV)
    dm_ctx = ToolContext(
        scope=dm_scope,
        actor=Actor("user", ADMIN, "admin", True),
        memory=ScopedMemory(rt.db, dm_scope),
        db=rt.db,
        registry=ToolRegistry(),
        source="llm",
        config=rt.config,
        event_id="su58-direct-same",
    )
    repeated = _h_send_sticker(dm_ctx, {"tag": "开心"})
    assert not repeated.ok and repeated.error == "sticker_recently_sent"

    group_scope = Scope("group", GROUP_SCOPE, GROUP)
    group_ctx = ToolContext(
        scope=group_scope,
        actor=Actor("user", "u_synth_3", "丙"),
        memory=ScopedMemory(rt.db, group_scope),
        db=rt.db,
        registry=ToolRegistry(),
        source="llm",
        config=rt.config,
        event_id="su58-direct-other",
    )
    other = _h_send_sticker(group_ctx, {"tag": "开心"})
    assert other.ok and len(other.outbound_media) == 1
    assert len(_usage_rows(rt, DM_SCOPE)) == 1
    assert len(_usage_rows(rt, GROUP_SCOPE)) == 1
    assert _usage_rows(rt, GROUP_SCOPE)[0]["usage_count"] == 1
    rt.db.close()
