"""Phase 2 tests: quotes, SSRF guard, turtle soup, persona stickers, atomic reminders, analytics."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

import pytest

from wechat_agent.config import AgentConfig
from wechat_agent.core.scheduler import claim_due_digests, fire_due_reminders
from wechat_agent.core.session import SessionRuntime
from wechat_agent.core.tools import ToolRegistry
from wechat_agent.storage.db import Database
from wechat_agent.tools.all import register_all_tools
from wechat_agent.tools.games import get_active_soup
from wechat_agent.tools.schedule_tools import parse_reminder_spec
from wechat_agent.tools.web import validate_public_url
from wechat_agent.types import InboundEvent, LLMResponse, MediaAttachment, ToolCall

TZ_CN = timezone(timedelta(hours=8))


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
        return LLMResponse(content="OK")


def _make_rt(
    tmp_path: Path, responses: Sequence[LLMResponse] = (), *, optional_skills: tuple[str, ...] = (),
) -> tuple[SessionRuntime, ScriptedProvider]:
    pdir = tmp_path / "personas"
    pdir.mkdir()
    (pdir / "assistant.txt").write_text("测试助手", encoding="utf-8")
    (pdir / "klee.txt").write_text("可莉人设", encoding="utf-8")
    cfg = AgentConfig(
        data_dir=tmp_path / "data",
        personas_dir=pdir,
        skills_dir=Path(__file__).resolve().parents[1] / "skills",
        optional_skills=optional_skills,
        admin_user_id="wxid_admin",
        default_persona="klee",
        group_cooldown_s=0.0,
    )
    db = Database(cfg.db_path)
    prov = ScriptedProvider(responses)
    reg = ToolRegistry()
    register_all_tools(reg, config=cfg)
    return SessionRuntime(config=cfg, db=db, provider=prov, registry=reg), prov


def test_quotes_capture_isolation_and_delete(tmp_path: Path) -> None:
    rt, _ = _make_rt(tmp_path)
    rt.set_group_enabled("gA@chatroom", True, display_name="A群")
    rt.set_group_enabled("gB@chatroom", True, display_name="B群")

    # Ambient message in Group A -> zero-arg /录金句 captures it
    rt.handle_event(
        InboundEvent(
            event_id="qa-1",
            conversation_id="gA@chatroom",
            is_group=True,
            sender_id="wxid_xz",
            sender_name="小张",
            text="开机即毁灭！",
            mentioned=False,
        )
    )
    saved = rt.handle_event(
        InboundEvent(
            event_id="qa-2",
            conversation_id="gA@chatroom",
            is_group=True,
            sender_id="wxid_admin",
            sender_name="admin",
            text="/录金句",
            mentioned=True,
        )
    )
    assert "开机即毁灭" in saved.reply_text
    assert "小张" in saved.reply_text

    # Group B cannot see Group A's quote
    gb_q = rt.handle_event(
        InboundEvent(
            event_id="qb-1",
            conversation_id="gB@chatroom",
            is_group=True,
            sender_id="wxid_admin",
            sender_name="admin",
            text="/金句",
            mentioned=True,
        )
    )
    assert "还没有收录金句" in gb_q.reply_text

    # Non-admin cannot delete quote
    deny = rt.handle_event(
        InboundEvent(
            event_id="qa-3",
            conversation_id="gA@chatroom",
            is_group=True,
            sender_id="wxid_xz",
            sender_name="小张",
            text="/删金句 1",
            mentioned=True,
        )
    )
    assert "权限" in deny.reply_text

    # Admin deletes quote #1
    deleted = rt.handle_event(
        InboundEvent(
            event_id="qa-4",
            conversation_id="gA@chatroom",
            is_group=True,
            sender_id="wxid_admin",
            sender_name="admin",
            text="/删金句 1",
            mentioned=True,
        )
    )
    assert "已删除" in deleted.reply_text


def test_ssrf_guard_blocks_loopback_private_and_tailscale() -> None:
    for bad in (
        "http://127.0.0.1:8787/health",
        "http://192.168.1.1/admin",
        "http://100.64.0.1:8787/health",
        "file:///etc/passwd",
    ):
        with pytest.raises(ValueError):
            validate_public_url(bad)


def test_default_runtime_omits_optional_game_and_never_reads_old_game(tmp_path: Path) -> None:
    from wechat_agent.core.skills import collect_mounted_tools, load_skills

    rt, provider = _make_rt(tmp_path)
    group = "g1@chatroom"
    rt.set_group_enabled(group, True)
    statements: list[str] = []
    try:
        with rt.db.transaction() as conn:
            conn.execute(
                "INSERT INTO soup_games(scope_id,title,surface,truth,hint,started_at,updated_at) "
                "VALUES ('group:g1@chatroom','旧谜题','题','底','提示',1,1)"
            )
            conn.set_trace_callback(statements.append)
        rt.handle_event(InboundEvent("plain", group, True, "alice", "Alice", "你好", True))
        assert not any("soup_games" in sql for sql in statements)
        assert rt.registry.get("turtle_soup") is None
        assert all(rt.registry.match_command(c) is None for c in ("/海龟汤", "/soup"))
        assert "旧谜题" not in provider.calls[0]["instructions"]
        assert "海龟汤" not in provider.calls[0]["instructions"]
        assert "turtle_soup" not in load_skills(rt.config.skills_dir)
        assert "turtle_soup" not in collect_mounted_tools(rt.config.skills_dir, "游戏 金句 海龟汤")
        assert "save_quote" in collect_mounted_tools(rt.config.skills_dir, "金句")
        help_text = rt.handle_event(InboundEvent("menu", group, True, "wxid_admin", "Admin", "/帮助", True))
        assert "海龟汤" not in help_text.reply_text and "/金句" in help_text.reply_text
        assert get_active_soup(rt.db, "group:" + group)["title"] == "旧谜题"
    finally:
        rt.db.close()


def test_optional_game_requires_manifest_and_explicit_selection(tmp_path: Path, monkeypatch) -> None:
    from dataclasses import replace
    from wechat_agent.core.skills import collect_mounted_tools, render_skill_catalog

    monkeypatch.setenv("AGENT_OPTIONAL_SKILLS", " turtle_soup , ,../other ")
    cfg = AgentConfig.from_env(tmp_path / "no-env")
    skills = Path(__file__).resolve().parents[1] / "skills"
    selected = cfg.optional_skills
    assert "turtle_soup" in render_skill_catalog(skills, optional_skills=selected)
    assert collect_mounted_tools(skills, "海龟汤", optional_skills=selected) == {"turtle_soup"}
    assert "turtle_soup" not in collect_mounted_tools(skills, "金句", optional_skills=selected)
    missing = ToolRegistry()
    register_all_tools(missing, config=replace(cfg, skills_dir=tmp_path / "no-skills"))
    assert missing.get("turtle_soup") is None

    response = LLMResponse(tool_calls=(ToolCall(
        call_id="read", name="read_skill", arguments={"skill_name": "turtle_soup"},
    ),), finish_reason="tool_calls")
    for label, enabled in (("off", ()), ("on", selected)):
        root = tmp_path / label
        root.mkdir()
        rt, provider = _make_rt(root, [response], optional_skills=enabled)
        try:
            rt.set_group_enabled("g1@chatroom", True)
            rt.handle_event(InboundEvent("read", "g1@chatroom", True, "alice", "Alice", "看看玩法", True))
            before, after = provider.calls
            assert "turtle_soup" not in {t["function"]["name"] for t in before["tools"]}
            assert ("turtle_soup" in {t["function"]["name"] for t in after["tools"]}) == bool(enabled)
        finally:
            rt.db.close()


def test_turtle_soup_lifecycle_and_solve(tmp_path: Path) -> None:
    rt, provider = _make_rt(
        tmp_path,
        [
            LLMResponse(
                content="",
                tool_calls=(ToolCall(call_id="sg1", name="turtle_soup", arguments={"action": "guess", "question": "是灵异事件吗？"}),),
                finish_reason="tool_calls",
            ),
            LLMResponse(content="不是，方向偏了哦～"),
            LLMResponse(content="不是哦，方向偏了！"),
            LLMResponse(
                content="",
                tool_calls=(ToolCall(call_id="sr1", name="reminder", arguments={"action": "add", "when": "30分钟后", "content": "下班打卡"}),),
                finish_reason="tool_calls",
            ),
            LLMResponse(content="好哒，30分钟后提醒你下班打卡！"),
            LLMResponse(
                content="",
                tool_calls=(ToolCall(call_id="sg2", name="turtle_soup", arguments={"action": "guess", "question": "我猜出完整真相了！"}),),
                finish_reason="tool_calls",
            ),
            LLMResponse(content="恭喜你答对核心真相啦！[[SOUP_SOLVED]]"),
            LLMResponse(content="🎉 汤底揭晓！恭喜答对！"),
        ],
        optional_skills=("turtle_soup",),
    )
    rt.set_group_enabled("g1@chatroom", True, display_name="游戏群")

    start = rt.handle_event(
        InboundEvent(
            event_id="s-1",
            conversation_id="g1@chatroom",
            is_group=True,
            sender_id="wxid_xz",
            sender_name="小张",
            text="/海龟汤",
            mentioned=True,
        )
    )
    assert "海龟汤开局" in start.reply_text
    assert get_active_soup(rt.db, "group:g1@chatroom") is not None

    hint = rt.handle_event(
        InboundEvent(
            event_id="s-2",
            conversation_id="g1@chatroom",
            is_group=True,
            sender_id="wxid_xz",
            sender_name="小张",
            text="/海龟汤 提示",
            mentioned=True,
        )
    )
    assert "提示：" in hint.reply_text

    g1 = rt.handle_event(
        InboundEvent(
            event_id="s-3",
            conversation_id="g1@chatroom",
            is_group=True,
            sender_id="wxid_xz",
            sender_name="小张",
            text="是灵异事件吗？",
            mentioned=True,
        )
    )
    assert g1.reason == "agent_replied"
    assert "当前会话有一局进行中的海龟汤" in provider.calls[0]["instructions"]
    assert "turtle_soup" in {t["function"]["name"] for t in provider.calls[0]["tools"]}
    assert get_active_soup(rt.db, "group:g1@chatroom")["rounds"] == 1

    # Mid-game reminder MUST NOT be hijacked by active soup game
    rem = rt.handle_event(
        InboundEvent(
            event_id="s-rem",
            conversation_id="g1@chatroom",
            is_group=True,
            sender_id="wxid_xz",
            sender_name="小张",
            text="30分钟后提醒我下班打卡",
            mentioned=True,
        )
    )
    assert rem.reason == "agent_replied"
    with rt.db.read() as conn:
        assert int(conn.execute("SELECT COUNT(*) FROM reminders WHERE status = 'active'").fetchone()[0]) == 1

    g2 = rt.handle_event(
        InboundEvent(
            event_id="s-4",
            conversation_id="g1@chatroom",
            is_group=True,
            sender_id="wxid_xz",
            sender_name="小张",
            text="我猜出完整真相了！",
            mentioned=True,
        )
    )
    assert "汤底揭晓" in g2.reply_text
    assert get_active_soup(rt.db, "group:g1@chatroom") is None


def test_persona_sticker_upload_and_native_llm_send(tmp_path: Path) -> None:
    rt, _ = _make_rt(
        tmp_path,
        [
            # `/存表情` ingestion calls the vision provider once to caption the new asset.
            LLMResponse(content='{"tags":["开心"],"caption":"笑脸"}'),
            LLMResponse(
                content="",
                tool_calls=(ToolCall(call_id="st-1", name="send_sticker", arguments={"tag": "开心"}),),
                finish_reason="tool_calls",
            ),
            LLMResponse(content="好耶！今天超开心！"),
        ],
    )

    # 1. Admin arms /存表情 开心 and sends an image
    arm = rt.handle_event(
        InboundEvent(
            event_id="stk-arm",
            conversation_id="wxid_admin",
            is_group=False,
            sender_id="wxid_admin",
            sender_name="admin",
            text="/存表情 开心",
        )
    )
    assert "3 分钟内" in arm.reply_text

    fake_img = tmp_path / "happy.png"
    fake_img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    saved = rt.handle_event(
        InboundEvent(
            event_id="stk-img",
            conversation_id="wxid_admin",
            is_group=False,
            sender_id="wxid_admin",
            sender_name="admin",
            text="",
            media=(MediaAttachment(kind="image", mime="image/png", local_path=str(fake_img)),),
        )
    )
    assert saved.reason == "sticker_saved"
    assert (rt.config.stickers_dir / "klee" / "开心.png").is_file()

    # 2. Normal chat triggers native LLM `send_sticker` tool -> enqueues BOTH text + image outbound
    chat = rt.handle_event(
        InboundEvent(
            event_id="stk-chat",
            conversation_id="wxid_admin",
            is_group=False,
            sender_id="wxid_admin",
            sender_name="admin",
            text="发个开心表情庆祝一下！",
        )
    )
    assert chat.reply_text == "好耶！今天超开心！"
    assert len(chat.outbound_ids) == 2

    with rt.db.read() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT kind, text, media_url FROM outbound_commands WHERE command_id IN (?, ?) ORDER BY created_at ASC",
                chat.outbound_ids,
            ).fetchall()
        ]
    kinds = {r["kind"] for r in rows}
    assert kinds == {"text", "image"}
    img_row = next(r for r in rows if r["kind"] == "image")
    assert img_row["media_url"] == "/wechat/agent/stickers/klee/开心.png"


def test_atomic_reminders_and_digest_claim(tmp_path: Path) -> None:
    rt, _ = _make_rt(tmp_path)

    # Parse test
    base_dt = datetime(2026, 12, 11, 20, 0, tzinfo=TZ_CN)
    ts, rep, txt = parse_reminder_spec("每天 20:30 刷两道算法题", now_dt=base_dt)
    assert rep == "daily"
    assert txt == "刷两道算法题"
    assert datetime.fromtimestamp(ts, TZ_CN).hour == 20
    assert datetime.fromtimestamp(ts, TZ_CN).minute == 30

    # Insert one-shot reminder already due and verify single-transaction fire
    now = time.time()
    with rt.db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO reminders
                (scope_id, conversation_id, creator_id, content, trigger_at, repeat_spec, status, created_at, updated_at)
            VALUES ('dm:wxid_admin', 'wxid_admin', 'wxid_admin', '喝水休息', ?, '', 'active', ?, ?)
            """,
            (now - 5.0, now - 60.0, now - 60.0),
        )

    fired_ids = fire_due_reminders(rt.db, now=now)
    assert len(fired_ids) == 1
    # Firing again immediately produces 0 duplicates
    assert fire_due_reminders(rt.db, now=now) == []

    with rt.db.read() as conn:
        rem = conn.execute("SELECT status FROM reminders WHERE id = 1").fetchone()
        cmd = conn.execute("SELECT text, status FROM outbound_commands WHERE command_id = ?", (fired_ids[0],)).fetchone()
    assert rem["status"] == "fired"
    assert "喝水休息" in cmd["text"]
    assert cmd["status"] == "pending"

    # Daily digest claim is idempotent per day
    rt.set_group_enabled("gd@chatroom", True, display_name="日报群")
    rt.handle_event(
        InboundEvent(
            event_id="dg-set",
            conversation_id="gd@chatroom",
            is_group=True,
            sender_id="wxid_admin",
            sender_name="admin",
            text="/日报 21:00",
            mentioned=True,
        )
    )
    dt_before = datetime(2026, 12, 11, 20, 59, tzinfo=TZ_CN)
    dt_after = datetime(2026, 12, 11, 21, 5, tzinfo=TZ_CN)
    assert claim_due_digests(rt.db, now_dt=dt_before) == []
    claimed = claim_due_digests(rt.db, now_dt=dt_after)
    assert len(claimed) == 1
    assert claimed[0][1] == "gd@chatroom"
    # Second check same day does not re-claim
    assert claim_due_digests(rt.db, now_dt=dt_after) == []


def test_profile_and_summary_do_not_pollute_long_term_memory(tmp_path: Path) -> None:
    rt, _ = _make_rt(
        tmp_path,
        [
            LLMResponse(content="**娱乐头衔**：深夜问号裁判。"),
            LLMResponse(content="**要点**：大家聊了开机和代码架构。"),
        ],
    )
    rt.set_group_enabled("gp@chatroom", True, display_name="画像群")
    for idx, txt in enumerate(("今天准备开机吗", "架构重构看着挺干净", "？"), start=1):
        rt.handle_event(
            InboundEvent(
                event_id=f"gp-m-{idx}",
                conversation_id="gp@chatroom",
                is_group=True,
                sender_id="wxid_xz",
                sender_name="小张",
                text=txt,
                mentioned=False,
            )
        )

    prof = rt.handle_event(
        InboundEvent(
            event_id="gp-prof",
            conversation_id="gp@chatroom",
            is_group=True,
            sender_id="wxid_admin",
            sender_name="admin",
            text="/画像 小张",
            mentioned=True,
        )
    )
    assert "群友画像 · 小张" in prof.reply_text
    assert "娱乐头衔：深夜问号裁判。" in prof.reply_text

    summ = rt.handle_event(
        InboundEvent(
            event_id="gp-sum",
            conversation_id="gp@chatroom",
            is_group=True,
            sender_id="wxid_admin",
            sender_name="admin",
            text="/总结 今日",
            mentioned=True,
        )
    )
    assert "群聊总结" in summ.reply_text
    assert "要点：大家聊了开机和代码架构。" in summ.reply_text

    # Confirm zero rows were written into long-term `memory_items`
    with rt.db.read() as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM memory_items").fetchone()[0]
    assert cnt == 0


def test_party_games_only_add_instructions(tmp_path: Path) -> None:
    from wechat_agent.core.skills import SkillCatalog, render_skill_catalog

    group = "g1@chatroom"
    response = LLMResponse(tool_calls=(ToolCall(
        call_id="read", name="read_skill", arguments={"skill_name": "party_games"},
    ),), finish_reason="tool_calls")
    reads = []
    for label, selected in (("default", ()), ("on", ("party_games",)),
                            ("both", ("turtle_soup", "party_games")), ("off", ())):
        root = tmp_path / label
        root.mkdir()
        rt, provider = _make_rt(root, [response], optional_skills=selected)
        statements = []
        try:
            rt.set_group_enabled(group, True)
            with rt.db.transaction() as conn:
                conn.set_trace_callback(statements.append)
            rt.handle_event(InboundEvent("play", group, True, "alice", "Alice", "来玩猜词吧", True))
            before, after = provider.calls
            enabled = "party_games" in selected
            catalog = SkillCatalog.read(rt.config.skills_dir, selected)
            assert ("飞花令" in before["instructions"]) == enabled
            assert ("party_games" in before["instructions"]) == enabled
            assert ("turtle_soup" in before["instructions"]) == ("turtle_soup" in selected)
            assert catalog.render() == render_skill_catalog(rt.config.skills_dir, optional_skills=selected)
            assert catalog.render(1).count("\n") == 1
            assert ("飞花令" in after["messages"][-1]["content"]) == enabled
            assert "飞花令" not in next(s.body for s in catalog.skills if s.name == "group_games")
            assert catalog.mounted("金句") == {"save_quote", "random_quote"}
            assert not catalog.mounted("猜词和飞花令")
            assert len(catalog.match("20 个问题")) == int(enabled)
            assert before["tools"] == after["tools"]
            assert not rt.registry.get("party_games")
            if "turtle_soup" not in selected:
                assert not any("soup_games" in sql for sql in statements)
                reads.append(sum(sql.lstrip().upper().startswith("SELECT") for sql in statements))
            menu = rt.handle_event(InboundEvent("menu", group, True, "wxid_admin", "Admin", "/帮助", True))
            assert "猜词" not in menu.reply_text and "/金句" in menu.reply_text
        finally:
            rt.db.close()
    assert len(set(reads)) == 1
