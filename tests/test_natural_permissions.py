"""Tests for natural-language tools, member reminders, auto-memory, non-delegatable grants, and dynamic policies."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from wechat_agent.config import AgentConfig
from wechat_agent.core.session import SessionRuntime
from wechat_agent.core.tools import ToolRegistry
from wechat_agent.storage.db import Database
from wechat_agent.tools.all import register_all_tools
from wechat_agent.types import InboundEvent, LLMResponse, ToolCall


class ScriptedProvider:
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
        return LLMResponse(content="搞定啦！")


def _make_rt(
    tmp_path: Path, responses: Sequence[LLMResponse] = (), *, optional_skills: tuple[str, ...] = (),
) -> tuple[SessionRuntime, ScriptedProvider]:
    pdir = tmp_path / "personas"
    pdir.mkdir()
    (pdir / "assistant.txt").write_text("测试助手", encoding="utf-8")
    cfg = AgentConfig(
        data_dir=tmp_path / "data",
        personas_dir=pdir,
        skills_dir=Path(__file__).resolve().parents[1] / "skills",
        optional_skills=optional_skills,
        admin_user_id="wxid_super",
        group_cooldown_s=0.0,
    )
    db = Database(cfg.db_path)
    prov = ScriptedProvider(responses)
    reg = ToolRegistry()
    register_all_tools(reg, config=cfg)
    return SessionRuntime(config=cfg, db=db, provider=prov, registry=reg), prov


def test_granted_group_mod_can_manage_group_but_cannot_redelegate_or_cross_groups(tmp_path: Path) -> None:
    rt, prov = _make_rt(
        tmp_path,
        [
            # 1. Even super-admin chatting in NL MUST NOT see control-plane tools (confused-deputy defense)
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        call_id="g1",
                        name="grant_permission",
                        arguments={"target": "小张", "capability": "群小管"},
                    ),
                ),
                finish_reason="tool_calls",
            ),
            LLMResponse(content="请使用 /赋权 命令哦！"),
            # 2. 小张 tries to verbally re-delegate permission to 小明 -> must be blocked
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        call_id="g2",
                        name="grant_permission",
                        arguments={"target": "小明", "capability": "群小管"},
                    ),
                ),
                finish_reason="tool_calls",
            ),
            LLMResponse(content="不行哦，只有超级管理员能赋权。"),
        ],
    )
    rt.set_group_enabled("gA@chatroom", True, display_name="A群")
    rt.set_group_enabled("gB@chatroom", True, display_name="B群")

    # Seed members in Group A & a quote
    rt.handle_event(InboundEvent("m1", "gA@chatroom", True, "wxid_xz", "小张", "大家好", False))
    rt.handle_event(InboundEvent("m2", "gA@chatroom", True, "wxid_xm", "小明", "我来了", False))
    rt.handle_event(InboundEvent("q1", "gA@chatroom", True, "wxid_super", "admin", "/录金句 测试金句", True))

    # Control-plane tools MUST NEVER be exposed to LLM even for super-admin
    rt.handle_event(
        InboundEvent("gr-nl", "gA@chatroom", True, "wxid_super", "admin", "把小张设成这个群的小管", True)
    )
    admin_tool_names = {t["function"]["name"] for t in prov.calls[0]["tools"]}
    for ctrl in (
        "grant_permission",
        "revoke_permission",
        "list_permissions",
        "update_group_policy",
        "toggle_group_feature",
        "group_digest",
        "group_chime",
        "group_proactive",
        "group_auto_url",
        "group_free_reply",
    ):
        assert ctrl not in admin_tool_names
    admin_tool_reply = [m for m in prov.calls[1]["messages"] if m.get("role") == "tool"][-1]["content"]
    assert '"ok": false' in admin_tool_reply

    # Super-admin grants group_mod via explicit slash command
    res_grant = rt.handle_event(
        InboundEvent("gr-1", "gA@chatroom", True, "wxid_super", "admin", "/赋权 小张 群小管", True)
    )
    assert "小管" in res_grant.reply_text

    # Now 小张 CAN delete quote in Group A and record 小明's trait in Group A
    del_ok = rt.handle_event(InboundEvent("d-ok", "gA@chatroom", True, "wxid_xz", "小张", "/删金句 1", True))
    assert "已删除" in del_ok.reply_text
    mem_ok = rt.handle_event(InboundEvent("mem-ok", "gA@chatroom", True, "wxid_xz", "小张", "/记人 小明 爱喝奶茶", True))
    assert "已记住" in mem_ok.reply_text

    # BUT 小张 CANNOT re-delegate to 小明 (neither via slash nor via LLM!)
    slash_deny = rt.handle_event(InboundEvent("rd-1", "gA@chatroom", True, "wxid_xz", "小张", "/赋权 小明 群小管", True))
    assert "仅超级管理员" in slash_deny.reply_text

    rt.handle_event(InboundEvent("rd-2", "gA@chatroom", True, "wxid_xz", "小张", "把小明也设成小管吧", True))
    gn_tool_names = {t["function"]["name"] for t in prov.calls[2]["tools"]}
    assert "grant_permission" not in gn_tool_names
    assert "update_group_policy" not in gn_tool_names
    tool_reply = [m for m in prov.calls[3]["messages"] if m.get("role") == "tool"][-1]["content"]
    assert '"ok": false' in tool_reply

    # AND 小张's Group A grant does NOT work in Group B!
    rt.handle_event(InboundEvent("gb-q", "gB@chatroom", True, "wxid_super", "admin", "/录金句 B群金句", True))
    gb_deny = rt.handle_event(InboundEvent("gb-del", "gB@chatroom", True, "wxid_xz", "小张", "/删金句 2", True))
    assert "权限" in gb_deny.reply_text


def test_member_reminders_limits_ownership_and_verbal_policy_update(tmp_path: Path) -> None:
    requests = [
        {"action": "add", "when": "30分钟后", "content": "喝水"},
        {"action": "add", "when": "40分钟后", "content": "跑步"},
        {"action": "add", "when": "每天 09:00", "content": "打卡"},
        {"action": "delete", "reminder_id": 1},
        {"action": "delete", "reminder_id": 1},
    ]
    replies = []
    for index, args in enumerate(requests):
        replies.append(LLMResponse(tool_calls=(ToolCall(f"r{index}", "reminder", args),)))
        replies.append(LLMResponse(content="收到"))
    rt, _ = _make_rt(tmp_path, replies)
    rt.set_group_enabled("g1@chatroom", True, display_name="测试群")

    # Super-admin updates reminder_user_limit -> 1 via slash command
    up = rt.handle_event(InboundEvent("pol-1", "g1@chatroom", True, "wxid_super", "admin", "/策略 提醒上限 1", True))
    assert "1" in up.reply_text

    # Member 小张 sets 1st one-shot reminder -> succeeds
    r1 = rt.handle_event(InboundEvent("rm-1", "g1@chatroom", True, "wxid_xz", "小张", "30分钟后提醒我喝水", True))
    assert "已设定提醒 #1" in r1.tool_traces[0].result_summary

    # 2nd reminder hits dynamic limit (1)
    r2 = rt.handle_event(InboundEvent("rm-2", "g1@chatroom", True, "wxid_xz", "小张", "40分钟后提醒我跑步", True))
    assert "上限 1 条" in r2.tool_traces[0].result_summary

    # Member cannot set daily repeat reminder
    r_rep = rt.handle_event(InboundEvent("rm-3", "g1@chatroom", True, "wxid_xz", "小张", "每天 09:00 提醒我打卡", True))
    assert "一次性提醒" in r_rep.tool_traces[0].result_summary

    # Another member 小明 cannot delete 小张's reminder #1
    del_other = rt.handle_event(InboundEvent("rm-4", "g1@chatroom", True, "wxid_xm", "小明", "取消第一个提醒", True))
    assert "只能取消你自己" in del_other.tool_traces[0].result_summary

    # 小张 CAN cancel their own reminder #1
    del_own = rt.handle_event(InboundEvent("rm-5", "g1@chatroom", True, "wxid_xz", "小张", "请取消我创建的编号1的提醒", True))
    assert "已取消提醒 #1" in del_own.tool_traces[0].result_summary


def test_dynamic_feature_toggle_and_auto_self_memory_cap(tmp_path: Path) -> None:
    rt, prov = _make_rt(
        tmp_path,
        [
            # 小张 chats 3 self-preferences -> oldest trimmed cleanly to cap 2
            LLMResponse(
                tool_calls=(
                    ToolCall(call_id="m1", name="memory", arguments={"action": "save_self", "content": "习惯1：爱喝美式"}),
                    ToolCall(call_id="m2", name="memory", arguments={"action": "save_self", "content": "习惯2：用Arch Linux"}),
                    ToolCall(call_id="m3", name="memory", arguments={"action": "save_self", "content": "习惯3：晚上10点在线"}),
                ),
                finish_reason="tool_calls",
            ),
            LLMResponse(content="记住啦！"),
        ],
        optional_skills=("turtle_soup",),
    )
    rt.set_group_enabled("g2@chatroom", True, display_name="功能群")

    opened = rt.handle_event(InboundEvent("tf-0", "g2@chatroom", True, "wxid_xz", "小张", "/soup", True))
    assert "海龟汤开局" in opened.reply_text
    rt.handle_event(InboundEvent("tf-1", "g2@chatroom", True, "wxid_super", "admin", "/功能开关 海龟汤 off", True))
    rt.handle_event(InboundEvent("tf-2", "g2@chatroom", True, "wxid_super", "admin", "/策略 自动记忆上限 2", True))

    # Regular member trying /海龟汤 is blocked
    blocked = rt.handle_event(InboundEvent("tf-3", "g2@chatroom", True, "wxid_xz", "小张", "/海龟汤", True))
    assert "已关闭该功能" in blocked.reply_text

    # Regular member chatting does NOT see turtle_soup in LLM tools, and auto-memory enforces cap=2
    rt.handle_event(InboundEvent("tf-4", "g2@chatroom", True, "wxid_xz", "小张", "我爱喝美式、用Arch、晚上10点在线", True))
    member_llm_tools = {t["function"]["name"] for t in prov.calls[0]["tools"]}
    assert "turtle_soup" not in member_llm_tools
    assert "当前会话有一局进行中的海龟汤" not in prov.calls[0]["instructions"]
    assert "memory" in member_llm_tools

    with rt.db.read() as conn:
        rows = conn.execute(
            "SELECT content FROM memory_items WHERE scope_id = 'group:g2@chatroom' AND subject_id = 'wxid_xz'"
        ).fetchall()
    assert len(rows) == 2
    saved_texts = {str(r["content"]) for r in rows}
    assert "习惯3：晚上10点在线" in saved_texts


def test_wake_word_boundary_sticky_dialog_and_free_reply(tmp_path: Path) -> None:
    from wechat_agent.core.session import (
        build_dynamic_candidate_terms,
        matches_candidate_terms,
    )
    from wechat_agent.memory.context import load_persona_meta

    # Persona frontmatter drives dynamic aliases (zero hardcoded character names in Python!)
    pdir = tmp_path / "p_meta"
    pdir.mkdir()
    (pdir / "hutao.md").write_text("---\nname: 胡桃\naliases: [胡桃, 堂主]\n---\n我是往生堂堂主。", encoding="utf-8")
    aliases, body = load_persona_meta(pdir, "hutao")
    assert aliases == ("胡桃", "堂主") and "往生堂" in body and "---" not in body

    terms = build_dynamic_candidate_terms(self_nick="星际派蒙", persona_aliases=aliases)
    assert "胡桃" in terms and "堂主" in terms and "星际派蒙" in terms and "派蒙" in terms
    assert matches_candidate_terms("秦始皇派蒙恬北击匈奴", terms)

    rt, prov = _make_rt(
        tmp_path,
        [
            # 1. "秦始皇派蒙恬" enters Left-Brain ReplyPlanner -> skip (Right-Brain NOT called!)
            LLMResponse(content='{"action":"skip","reason":"历史人名巧合"}'),
            # 2. Direct address to persona alias -> Left-Brain approves, Right-Brain replies & opens 45s dialog
            LLMResponse(content='{"action":"reply","reason":"在叫小助手","hint":"正常回答"}'),
            LLMResponse(content="好哒我听见啦！"),
            # 3. Follow-up within 45s -> Left-Brain approves, Right-Brain replies
            LLMResponse(content='{"action":"reply","reason":"追问运势","hint":"顺着答明天"}'),
            LLMResponse(content="收到追问！"),
            # 4. free_reply mode -> Left-Brain approves, Right-Brain replies
            LLMResponse(content='{"action":"reply","reason":"免艾特模式正常互动","hint":"简短回应"}'),
            LLMResponse(content="免艾特模式已响应！"),
        ],
    )
    (rt.config.personas_dir / "assistant.md").write_text(
        "---\nname: 小助手\naliases: [小助手]\n---\n测试助手", encoding="utf-8"
    )
    rt.sync_heartbeat(startup=False, self_nick="星际派蒙")
    rt.set_group_enabled("g_wake@chatroom", True, display_name="唤醒测试群")

    # 1. Historical idiom hits prefilter -> Left-Brain ReplyPlanner returns skip -> zero outbound, zero turns!
    r_skip = rt.handle_event(
        InboundEvent(
            event_id="w-1",
            conversation_id="g_wake@chatroom",
            is_group=True,
            sender_id="wxid_xz",
            sender_name="小张",
            text="秦始皇派蒙恬北击匈奴",
            mentioned=False,
        )
    )
    assert r_skip.ambient_only and r_skip.reason == "planner_skip" and r_skip.reply_text == ""
    assert "读空气决策器" in prov.calls[0]["instructions"]

    # 2. Unrelated chat spends ZERO tokens (filtered out before LLM)
    calls_before = len(prov.calls)
    r_amb = rt.handle_event(
        InboundEvent(
            event_id="w-1b",
            conversation_id="g_wake@chatroom",
            is_group=True,
            sender_id="wxid_xz",
            sender_name="小张",
            text="今天晚饭吃啥",
            mentioned=False,
        )
    )
    assert r_amb.ambient_only and len(prov.calls) == calls_before

    # 3. Dynamic persona alias from frontmatter triggers without @ AND opens 90s sticky window
    r_wake = rt.handle_event(
        InboundEvent(
            event_id="w-2",
            conversation_id="g_wake@chatroom",
            is_group=True,
            sender_id="wxid_xz",
            sender_name="小张",
            text="小助手帮我看看今天运势",
            mentioned=False,
        )
    )
    assert r_wake.reason == "agent_replied"

    # 4. Follow-up from SAME speaker within 90s enters semantic gate & replies without @
    r_follow = rt.handle_event(
        InboundEvent(
            event_id="w-3",
            conversation_id="g_wake@chatroom",
            is_group=True,
            sender_id="wxid_xz",
            sender_name="小张",
            text="那明天呢？",
            mentioned=False,
        )
    )
    assert r_follow.reason == "agent_replied"

    # 5. Different speaker does NOT inherit wxid_xz's sticky dialog window
    r_other = rt.handle_event(
        InboundEvent(
            event_id="w-4",
            conversation_id="g_wake@chatroom",
            is_group=True,
            sender_id="wxid_other",
            sender_name="路人",
            text="今天天气真好",
            mentioned=False,
        )
    )
    assert r_other.ambient_only

    # 6. '没事了' dismisses wxid_xz's sticky window immediately
    r_dismiss = rt.handle_event(
        InboundEvent(
            event_id="w-5",
            conversation_id="g_wake@chatroom",
            is_group=True,
            sender_id="wxid_xz",
            sender_name="小张",
            text="没事了",
            mentioned=False,
        )
    )
    assert r_dismiss.ambient_only

    # 7. Admin enables `/免艾特 on` -> any message enters semantic gate without @
    r_on = rt.handle_event(
        InboundEvent(
            event_id="w-6",
            conversation_id="g_wake@chatroom",
            is_group=True,
            sender_id="wxid_super",
            sender_name="admin",
            text="/免艾特 on",
            mentioned=True,
        )
    )
    assert "开启" in r_on.reply_text
    r_free = rt.handle_event(
        InboundEvent(
            event_id="w-7",
            conversation_id="g_wake@chatroom",
            is_group=True,
            sender_id="wxid_other",
            sender_name="路人",
            text="随便说句话测试免艾特",
            mentioned=False,
        )
    )
    assert r_free.reason == "agent_replied"
