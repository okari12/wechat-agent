"""Tests for long-text .txt file delivery, essay bubble guard, and proactive brevity guidance."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

from wechat_agent.config import AgentConfig
from wechat_agent.core.bubbles import BUBBLE_MAX_TOTAL_CHARS, split_conversational_bubbles
from wechat_agent.core.loop import LoopResult
from wechat_agent.core.rendering import LONG_TEXT_FILE_CHARS, RenderedReply
from wechat_agent.core.session import SessionRuntime
from wechat_agent.core.tools import ToolRegistry
from wechat_agent.core.voice_delivery import VoicePlan
from wechat_agent.storage.db import Database
from wechat_agent.types import Actor, LLMResponse, OutboundItem, Scope


def test_long_or_multi_paragraph_text_is_not_flattened_into_bubbles() -> None:
    essay = "。".join(f"这是第{i}句稍微长一点的段落测试内容" for i in range(1, 25)) + "。"
    assert len(essay) > BUBBLE_MAX_TOTAL_CHARS
    assert split_conversational_bubbles(essay) == [essay]

    four_paras = "第一段测试内容凑够长度。\n\n第二段测试内容凑够长度。\n\n第三段测试内容凑够长度。\n\n第四段测试内容凑够长度。"
    assert split_conversational_bubbles(four_paras) == [four_paras]


def test_long_text_reply_converts_to_intro_plus_txt_file(tmp_path: Path) -> None:
    cfg = AgentConfig(data_dir=tmp_path)
    db = Database(cfg.db_path)

    class _DummyProvider:
        def chat(self, *, instructions: str, messages: Sequence[dict[str, Any]], tools=(), **kw) -> LLMResponse:
            return LLMResponse(content="ok")

    rt = SessionRuntime(db=db, config=cfg, provider=_DummyProvider(), registry=ToolRegistry())
    scope = Scope("group", "group:g1@chatroom", "g1@chatroom", display_name="测试群")
    long_letter = "致群友：\n\n" + "\n\n".join(f"第 {i} 段：这是一段认真排版的长文本内容，用来验证超长正文会自动保存成 txt 文件发送。" for i in range(1, 20))
    assert len(long_letter) >= LONG_TEXT_FILE_CHARS

    addr = {"mentions": [{"name": "alice", "userId": "u1"}]}
    res = LoopResult(
        final_text=long_letter,
        outbound_items=(OutboundItem(kind="text", text=long_letter, addressing=addr),),
        turn_messages=(),
        model_turns=1,
        tool_calls_executed=0,
    )
    rendered = RenderedReply(result=res, voice=VoicePlan(False, False, False, "", 0))
    rendered.prepare(rt, scope, Actor("user", "u1", "alice"), "ev_long", "keqing", bubbles=True)

    assert len(rendered.items) == 2
    assert rendered.items[0].kind == "text"
    assert "txt 文件" in rendered.items[0].text
    assert rendered.items[0].addressing == addr
    assert rendered.items[1].kind == "file"
    assert rendered.items[1].media_file.endswith(".txt")
    saved = cfg.media_dir / rendered.items[1].media_file
    assert saved.is_file()
    assert saved.read_text(encoding="utf-8").strip() == long_letter
    db.close()
