"""Issue #115: reminder creation failures and uncertainty must never be confirmed as success."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

import pytest

from wechat_agent.config import AgentConfig
from wechat_agent.core.session import SessionRuntime
from wechat_agent.core.tools import ToolRegistry
from wechat_agent.storage.db import Database
from wechat_agent.tools import schedule_tools
from wechat_agent.tools.all import register_all_tools
from wechat_agent.types import InboundEvent, LLMResponse, ToolCall, ToolResult

CN = timezone(timedelta(hours=8))
ROOM = "synth114" + "@chatroom"
SCOPE = "group:" + ROOM
OTHER_ROOM = "synth114other" + "@chatroom"
OTHER_SCOPE = "group:" + OTHER_ROOM
FORBIDDEN_PROMISES = ("已设定", "到时提醒", "设置成功", "已创建", "已经设好")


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


def _make_runtime(tmp_path: Path, responses: Sequence[LLMResponse]) -> tuple[SessionRuntime, _SeqProvider]:
    pdir = tmp_path / "personas"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "assistant.md").write_text("---\nname: 测试助手\n---\n你是测试助手。", encoding="utf-8")
    cfg = AgentConfig(
        data_dir=tmp_path / "data",
        personas_dir=pdir,
        default_persona="assistant",
        admin_user_id="synth_admin_115",
        agent_token="fake-token-115",
        group_cooldown_s=0.0,
        burst_quiet_s=0.0,
        output_dedup_window_s=0.0,
    )
    db = Database(cfg.db_path)
    provider = _SeqProvider(responses)
    reg = ToolRegistry()
    register_all_tools(reg, config=cfg)
    rt = SessionRuntime(config=cfg, db=db, provider=provider, registry=reg)
    rt.set_group_enabled(ROOM, True)
    return rt, provider


def _event(eid: str, text: str = "五分钟后提醒我喝水", *, user: str = "alice", room: str = ROOM) -> InboundEvent:
    return InboundEvent(
        eid, room, True, user, "合成用户", text, mentioned=True, raw_msg_type="文本"
    )


def _add_call(call_id: str, when: str = "5分钟后", content: str = "喝水") -> LLMResponse:
    return LLMResponse(
        content="",
        tool_calls=(ToolCall(call_id, "reminder", {"action": "add", "when": when, "content": content}),),
        finish_reason="tool_calls",
    )


def _all_user_facing_text(rt: SessionRuntime, result) -> str:
    with rt.db.read() as conn:
        outbound = [r["text"] for r in conn.execute(
            "SELECT text FROM outbound_commands WHERE conversation_id=?", (ROOM,)
        ).fetchall()]
        history = [r["content"] for r in conn.execute(
            "SELECT content FROM normalized_messages WHERE scope_id=? AND is_bot=1", (SCOPE,)
        ).fetchall()]
    return "\n".join([result.reply_text or "", *outbound, *history])


def _reminders(rt: SessionRuntime, scope_id: str = SCOPE) -> list[dict[str, Any]]:
    with rt.db.read() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM reminders WHERE scope_id=? ORDER BY id", (scope_id,)
        ).fetchall()]


def _assert_no_success_promise(text: str) -> None:
    for phrase in FORBIDDEN_PROMISES:
        assert phrase not in text, f"unexpected success promise {phrase!r} in {text!r}"


@pytest.mark.parametrize("failure_mode", ["business", "exception"])
def test_two_failed_reminder_attempts_override_affirmative_model_reply(
    tmp_path: Path, monkeypatch, failure_mode: str
) -> None:
    rt, provider = _make_runtime(
        tmp_path,
        [
            _add_call("r1"),
            _add_call("r2"),
            LLMResponse(content="好的，已设定提醒，到时提醒你喝水。"),
        ],
    )
    calls = {"n": 0}

    def fail_create(ctx, trigger_ts, repeat_spec, content):
        calls["n"] += 1
        if failure_mode == "exception":
            raise RuntimeError("reminder storage unavailable")
        return ToolResult(
            ok=False,
            display_text="提醒创建失败，请稍后重试。",
            llm_summary="提醒创建失败",
            error="storage_failed",
        )

    monkeypatch.setattr(schedule_tools, "_create_reminder", fail_create)
    result = rt.handle_event(_event("fail-115", "五分钟后提醒我喝水"))

    assert calls["n"] == 2
    assert len(result.tool_traces) == 2
    assert all(t.authorized and t.executed and not t.ok for t in result.tool_traces)
    assert not _reminders(rt)
    with rt.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM reminder_requests").fetchone()[0] == 0
    text = _all_user_facing_text(rt, result)
    assert ("失败" in text or "无法确认" in text), text
    _assert_no_success_promise(text)
    if failure_mode == "exception":
        assert "无法确认" in text
    rt.db.close()


def test_successful_reminder_returns_real_trigger_time_and_content_without_duplicates(
    tmp_path: Path,
) -> None:
    rt, _ = _make_runtime(
        tmp_path,
        [
            LLMResponse(
                content="",
                tool_calls=(
                    ToolCall("s1", "reminder", {"action": "add", "when": "5分钟后", "content": "喝水"}),
                    ToolCall("s2", "reminder", {"action": "add", "when": "5分钟后", "content": "喝水"}),
                ),
                finish_reason="tool_calls",
            ),
            LLMResponse(content="好哒，明天早上九点提醒你喝水。"),
        ],
    )
    result = rt.handle_event(_event("success-115", "五分钟后提醒我喝水"))
    rows = _reminders(rt)
    assert len(rows) == 1
    row = rows[0]
    expected_time = datetime.fromtimestamp(float(row["trigger_at"]), CN).strftime("%Y-%m-%d %H:%M")
    text = _all_user_facing_text(rt, result)
    assert expected_time in text
    assert "喝水" in text
    assert "已设定提醒 #" in text
    assert "明天早上九点" not in text
    with rt.db.read() as conn:
        outbound = conn.execute(
            "SELECT text FROM outbound_commands WHERE conversation_id=?", (ROOM,)
        ).fetchall()
    assert len(outbound) == 1
    assert expected_time in outbound[0]["text"] and "喝水" in outbound[0]["text"]
    rt.db.close()


@pytest.mark.parametrize(
    "case",
    ["invalid_args", "permission", "limit"],
)
def test_invalid_permission_and_limit_failures_never_promise_success(
    tmp_path: Path, case: str
) -> None:
    if case == "invalid_args":
        rt, _ = _make_runtime(
            tmp_path,
            [
                _add_call("bad1", when="随便什么时候", content="喝水"),
                LLMResponse(content="已设定，到时提醒你喝水。"),
            ],
        )
        result = rt.handle_event(_event("invalid-115", "随便什么时候提醒我喝水"))
        assert not _reminders(rt)
    elif case == "permission":
        rt, _ = _make_runtime(
            tmp_path,
            [
                _add_call("perm1", when="每天 09:00", content="打卡"),
                LLMResponse(content="已设定，到时提醒你打卡。"),
            ],
        )
        result = rt.handle_event(_event("perm-115", "每天九点提醒我打卡"))
        assert not _reminders(rt)
        assert result.tool_traces[0].error == "repeat_forbidden"
    else:
        rt, _ = _make_runtime(
            tmp_path,
            [
                _add_call("limit1", when="5分钟后", content="喝水"),
                LLMResponse(content="已设定，到时提醒你喝水。"),
            ],
        )
        now = datetime.now(CN).timestamp()
        with rt.db.transaction() as conn:
            for i in range(3):
                conn.execute(
                    "INSERT INTO reminders(scope_id,conversation_id,creator_id,creator_name,content,"
                    "trigger_at,repeat_spec,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (SCOPE, ROOM, "alice", "合成用户", f"旧提醒{i}", now + 300 + i, "", "active", now, now),
                )
        before = len(_reminders(rt))
        result = rt.handle_event(_event("limit-115", "五分钟后提醒我喝水"))
        assert len(_reminders(rt)) == before == 3
        assert result.tool_traces[0].error == "user_limit_reached"

    text = _all_user_facing_text(rt, result)
    assert "失败" in text
    _assert_no_success_promise(text)
    rt.db.close()


@pytest.mark.parametrize("other_failure", ["query", "cancel", "unrelated"])
def test_list_delete_or_unrelated_failure_does_not_block_independent_success(
    tmp_path: Path, monkeypatch, other_failure: str
) -> None:
    extra: dict[str, Any]
    if other_failure == "query":
        extra = {"action": "list"}
    elif other_failure == "cancel":
        extra = {"action": "delete", "reminder_id": 999}
    else:
        extra = None
    calls = [ToolCall("add-ok", "reminder", {"action": "add", "when": "5分钟后", "content": "喝水"})]
    if extra is not None:
        calls.append(ToolCall("other", "reminder", extra))
    else:
        calls.append(ToolCall("other", "reminder", {"action": "bogus"}))

    rt, _ = _make_runtime(
        tmp_path,
        [
            LLMResponse(content="", tool_calls=tuple(calls), finish_reason="tool_calls"),
            LLMResponse(content="好哒，已设定。"),
        ],
    )
    if other_failure == "query":
        def fail_list(ctx, args):
            raise RuntimeError("list failed")

        monkeypatch.setattr(schedule_tools, "_h_list_reminders", fail_list)
    elif other_failure == "cancel":
        monkeypatch.setattr(
            schedule_tools,
            "_h_del_reminder",
            lambda ctx, args: ToolResult(ok=False, error="delete_failed", display_text="取消失败"),
        )
    result = rt.handle_event(_event(f"other-115-{other_failure}", "五分钟后提醒我喝水"))
    rows = _reminders(rt)
    assert len(rows) == 1
    expected_time = datetime.fromtimestamp(float(rows[0]["trigger_at"]), CN).strftime("%Y-%m-%d %H:%M")
    text = _all_user_facing_text(rt, result)
    assert expected_time in text and "喝水" in text
    assert "提醒创建失败" not in text
    assert "无法确认" not in text
    rt.db.close()


def test_failed_creation_never_uses_active_reminder_from_another_group(
    tmp_path: Path, monkeypatch
) -> None:
    rt, _ = _make_runtime(
        tmp_path,
        [
            _add_call("cross1"),
            _add_call("cross2"),
            LLMResponse(content="好的，已设定提醒，到时提醒你喝水。"),
        ],
    )
    rt.set_group_enabled(OTHER_ROOM, True)
    other = rt.handle_event(_event("other-old", "/提醒 5分钟后 开会", room=OTHER_ROOM))
    assert "已设定" in other.reply_text
    monkeypatch.setattr(
        schedule_tools,
        "_create_reminder",
        lambda *a, **kw: ToolResult(ok=False, error="storage_failed", display_text="创建失败"),
    )
    result = rt.handle_event(_event("cross-115", "五分钟后提醒我喝水"))
    assert not _reminders(rt)
    assert len(_reminders(rt, OTHER_SCOPE)) == 1
    text = _all_user_facing_text(rt, result)
    assert "失败" in text
    _assert_no_success_promise(text)
    rt.db.close()


def test_fake_success_without_active_record_is_reported_as_unconfirmed(tmp_path: Path, monkeypatch) -> None:
    rt, _ = _make_runtime(
        tmp_path,
        [
            _add_call("fake1"),
            LLMResponse(content="好的，已设定提醒，到时提醒你喝水。"),
        ],
    )

    def fake_add(ctx, args):
        return ToolResult(
            ok=True,
            data={"id": 999, "trigger_at": 1.0, "repeat": "", "next_local": "2026-01-01 09:00"},
            display_text="⏰ 已设定提醒 #999：2026-01-01 09:00\n内容：喝水",
            llm_summary="⏰ 已设定提醒 #999：2026-01-01 09:00\n内容：喝水",
        )

    monkeypatch.setattr(schedule_tools, "_h_add_reminder", fake_add)
    result = rt.handle_event(_event("fake-115", "五分钟后提醒我喝水"))
    assert not _reminders(rt)
    text = _all_user_facing_text(rt, result)
    assert "无法确认" in text
    _assert_no_success_promise(text)
    rt.db.close()


def test_failed_attempt_that_raises_after_insert_rolls_back_and_retry_creates_once(
    tmp_path: Path, monkeypatch
) -> None:
    rt, _ = _make_runtime(
        tmp_path,
        [
            _add_call("retry1"),
            _add_call("retry2"),
            LLMResponse(content="已设定，到时提醒你。"),
        ],
    )
    original = schedule_tools._create_reminder
    calls = {"n": 0}

    def flaky_create(ctx, trigger_ts, repeat_spec, content):
        calls["n"] += 1
        result = original(ctx, trigger_ts, repeat_spec, content)
        if calls["n"] == 1:
            raise RuntimeError("commit acknowledgement lost")
        return result

    monkeypatch.setattr(schedule_tools, "_create_reminder", flaky_create)
    result = rt.handle_event(_event("retry-115", "五分钟后提醒我喝水"))
    assert calls["n"] == 2
    rows = _reminders(rt)
    assert len(rows) == 1
    expected_time = datetime.fromtimestamp(float(rows[0]["trigger_at"]), CN).strftime("%Y-%m-%d %H:%M")
    text = _all_user_facing_text(rt, result)
    assert expected_time in text and "喝水" in text
    assert "提醒创建失败" not in text
    rt.db.close()
