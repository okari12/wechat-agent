"""Tests for strict DM / Group A / Group B isolation and atomic /forget semantics."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

from wechat_agent.config import AgentConfig
from wechat_agent.core.session import SessionRuntime
from wechat_agent.core.tools import ToolRegistry
from wechat_agent.storage.db import Database
from wechat_agent.tools.builtin import register_builtin_tools
from wechat_agent.types import InboundEvent, LLMResponse


class RecordingProvider:
    def __init__(self, reply: str = "收到") -> None:
        self.reply = reply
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
        self.calls.append(
            {
                "instructions": instructions,
                "messages": list(messages),
                "tools": list(tools),
                "session_key": session_key,
            }
        )
        return LLMResponse(content=self.reply)


def _make_runtime(tmp_path: Path) -> tuple[SessionRuntime, RecordingProvider]:
    personas_dir = tmp_path / "personas"
    personas_dir.mkdir()
    (personas_dir / "assistant.txt").write_text("你是测试助手。", encoding="utf-8")

    cfg = AgentConfig(
        data_dir=tmp_path / "data",
        personas_dir=personas_dir,
        admin_user_id="wxid_admin",
        group_cooldown_s=0.0,
    )
    db = Database(cfg.db_path)
    provider = RecordingProvider()
    reg = ToolRegistry()
    register_builtin_tools(reg, personas_dir=personas_dir, default_persona="assistant")
    rt = SessionRuntime(config=cfg, db=db, provider=provider, registry=reg)
    return rt, provider


def test_dm_group_a_group_b_hard_isolation(tmp_path: Path) -> None:
    rt, provider = _make_runtime(tmp_path)
    rt.set_group_enabled("groupA@chatroom", True, display_name="A群")
    rt.set_group_enabled("groupB@chatroom", True, display_name="B群")

    # 1. DM private secret for wxid_admin
    r1 = rt.handle_event(
        InboundEvent(
            event_id="e-dm-1",
            conversation_id="wxid_admin",
            is_group=False,
            sender_id="wxid_admin",
            sender_name="admin",
            text="/remember 私聊秘密：不吃辣且正在准备面试",
        )
    )
    assert "已记住" in r1.reply_text

    # 2. Group A trait for the SAME wxid_admin + Group A culture
    rt.handle_event(
        InboundEvent(
            event_id="e-ga-seen",
            conversation_id="groupA@chatroom",
            is_group=True,
            sender_id="wxid_admin",
            sender_name="admin",
            text="大家好",
            mentioned=False,
            group_name="A群",
        )
    )
    r2 = rt.handle_event(
        InboundEvent(
            event_id="e-ga-mem",
            conversation_id="groupA@chatroom",
            is_group=True,
            sender_id="wxid_admin",
            sender_name="admin",
            text="/记人 admin 在A群负责周五订羽毛球场",
            mentioned=True,
            group_name="A群",
        )
    )
    assert "已记住" in r2.reply_text

    # 3. Group B culture
    rt.handle_event(
        InboundEvent(
            event_id="e-gb-mem",
            conversation_id="groupB@chatroom",
            is_group=True,
            sender_id="wxid_admin",
            sender_name="admin",
            text="/记群 B群是二次元摸鱼群",
            mentioned=True,
            group_name="B群",
        )
    )

    # 4. Trigger LLM in Group A -> MUST see A群 trait, MUST NOT see DM secret or B群 culture
    rt.handle_event(
        InboundEvent(
            event_id="e-ga-chat",
            conversation_id="groupA@chatroom",
            is_group=True,
            sender_id="wxid_admin",
            sender_name="admin",
            text="周五什么安排？",
            mentioned=True,
            group_name="A群",
        )
    )
    last_msgs = str(provider.calls[-1]["messages"])
    assert "羽毛球场" in last_msgs
    assert "私聊秘密" not in last_msgs
    assert "二次元摸鱼群" not in last_msgs

    # 5. Trigger LLM in Group B -> MUST see B群 culture, MUST NOT see DM secret or A群 trait
    rt.handle_event(
        InboundEvent(
            event_id="e-gb-chat",
            conversation_id="groupB@chatroom",
            is_group=True,
            sender_id="wxid_admin",
            sender_name="admin",
            text="今天聊点啥",
            mentioned=True,
            group_name="B群",
        )
    )
    last_msgs_b = str(provider.calls[-1]["messages"])
    assert "二次元摸鱼群" in last_msgs_b
    assert "私聊秘密" not in last_msgs_b
    assert "羽毛球场" not in last_msgs_b


def test_forget_advances_context_version_while_new_keeps_memory(tmp_path: Path) -> None:
    rt, provider = _make_runtime(tmp_path)

    # Save a memory and chat about it
    mem_res = rt.handle_event(
        InboundEvent(
            event_id="e1",
            conversation_id="wxid_admin",
            is_group=False,
            sender_id="wxid_admin",
            sender_name="admin",
            text="/remember 我的暗号是蓝莓派",
        )
    )
    assert "#1" in mem_res.reply_text

    rt.handle_event(
        InboundEvent(
            event_id="e2",
            conversation_id="wxid_admin",
            is_group=False,
            sender_id="wxid_admin",
            sender_name="admin",
            text="我刚才说的暗号是蓝莓派，记住了吗？",
        )
    )
    assert "蓝莓派" in str(provider.calls[-1]["messages"])

    # /new keeps long-term memory, clears prior turns
    rt.handle_event(
        InboundEvent(
            event_id="e3",
            conversation_id="wxid_admin",
            is_group=False,
            sender_id="wxid_admin",
            sender_name="admin",
            text="/new",
        )
    )
    rt.handle_event(
        InboundEvent(
            event_id="e4",
            conversation_id="wxid_admin",
            is_group=False,
            sender_id="wxid_admin",
            sender_name="admin",
            text="你好",
        )
    )
    # Long-term memory still injected, prior turn "记住了吗" dropped
    msgs_after_new = str(provider.calls[-1]["messages"])
    assert "蓝莓派" in msgs_after_new
    assert "记住了吗" not in msgs_after_new

    # /forget 1 deletes memory AND advances context_version so old turns vanish too
    rt.handle_event(
        InboundEvent(
            event_id="e5",
            conversation_id="wxid_admin",
            is_group=False,
            sender_id="wxid_admin",
            sender_name="admin",
            text="/forget 1",
        )
    )
    rt.handle_event(
        InboundEvent(
            event_id="e6",
            conversation_id="wxid_admin",
            is_group=False,
            sender_id="wxid_admin",
            sender_name="admin",
            text="现在还记得什么？",
        )
    )
    msgs_after_forget = str(provider.calls[-1]["messages"])
    assert "蓝莓派" not in msgs_after_forget
    assert "你好" not in msgs_after_forget


def test_ambiguous_member_nickname_rejected(tmp_path: Path) -> None:
    rt, _ = _make_runtime(tmp_path)
    rt.set_group_enabled("g1@chatroom", True, display_name="重名测试群")

    for idx, uid in enumerate(("wxid_u1", "wxid_u2"), start=1):
        rt.handle_event(
            InboundEvent(
                event_id=f"amb-{idx}",
                conversation_id="g1@chatroom",
                is_group=True,
                sender_id=uid,
                sender_name="小明",
                text="嗨",
                mentioned=False,
            )
        )

    res = rt.handle_event(
        InboundEvent(
            event_id="amb-mark",
            conversation_id="g1@chatroom",
            is_group=True,
            sender_id="wxid_admin",
            sender_name="admin",
            text="/记人 小明 喜欢喝咖啡",
            mentioned=True,
        )
    )
    assert "重名" in res.reply_text
