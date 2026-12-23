"""Tests for Phase 3 V2 optional native quote-reply and true @mention addressing."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any, Sequence

from wechat_agent.config import AgentConfig
from wechat_agent.core.delivery import DeliveryQueue
from wechat_agent.core.loop import AgentLoop
from wechat_agent.core.rendering import RenderedReply
from wechat_agent.core.session import SessionRuntime
from wechat_agent.core.tools import ToolRegistry
from wechat_agent.core.voice_delivery import VoicePlan
from wechat_agent.memory.service import ScopedMemory
from wechat_agent.storage.db import Database
from wechat_agent.tools.all import register_all_tools
from wechat_agent.types import Actor, InboundEvent, LLMResponse, Scope, ToolCall


def test_reply_target_resolves_quote_and_mentions_and_keeps_only_first_bubble_addressed(
    tmp_path: Path,
) -> None:
    cfg = AgentConfig(data_dir=tmp_path)
    db = Database(cfg.db_path)
    reg = ToolRegistry()
    register_all_tools(reg, config=cfg)
    scope = Scope("group", "group:g1@chatroom", "g1@chatroom", display_name="测试群")
    now = time.time()
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO scopes(scope_id, scope_type, conversation_id, display_name, enabled, updated_at) "
            "VALUES (?, 'group', ?, '测试群', 1, ?)",
            (scope.scope_id, scope.conversation_id, now),
        )
        conn.execute(
            "INSERT INTO known_members(scope_id, user_id, display_name, aliases_json, last_seen_at) "
            "VALUES (?, 'u_lzz', 'lzz', '[\"LZZ\"]', ?)",
            (scope.scope_id, now),
        )
        conn.execute(
            "INSERT INTO normalized_messages(event_id, scope_id, server_msg_id, sender_id, sender_name, "
            "is_bot, msg_type, content, source_time, created_at) "
            "VALUES ('ev1', ?, '778899', 'u_lzz', 'lzz', 0, 'text', '五一准备去泰国玩几天', ?, ?)",
            (scope.scope_id, now, now),
        )

    class _Provider:
        def __init__(self) -> None:
            self.step = 0

        def chat(self, *, instructions: str, messages: Sequence[dict[str, Any]], tools=(), **kw) -> LLMResponse:
            self.step += 1
            if self.step == 1:
                return LLMResponse(
                    tool_calls=(
                        ToolCall(
                            "c1",
                            "reply_target",
                            {"quote_text": "去泰国", "quote_sender": "lzz", "mentions": ["LZZ"]},
                        ),
                    )
                )
            return LLMResponse(
                content="泰国五月确实挺热的，记得提前订好酒店和机票。另外防晒和驱蚊水一定要带齐，别临时在景区买贵的。"
            )

    prov = _Provider()
    loop = AgentLoop(provider=prov, registry=reg, db=db, config=cfg, max_model_turns=4, max_tool_calls=4)
    user_msg = {"role": "user", "content": "帮我引用lzz那句并@他提醒一下"}
    res = loop.run(
        scope=scope,
        actor=Actor("user", "u_okari", "okari"),
        memory=ScopedMemory(db, scope),
        instructions="你是刻晴。",
        messages=[user_msg],
        persisted_user_message=user_msg,
    )

    assert len(res.outbound_items) == 1
    addr = res.outbound_items[0].addressing
    assert addr is not None
    assert addr["quote"]["serverMsgId"] == "778899"
    assert addr["quote"]["sender"] == "lzz"
    assert addr["mentions"] == [{"name": "lzz", "userId": "u_lzz"}]

    # Bubble splitting preserves addressing ONLY on bubble 0.
    rt = SessionRuntime(db=db, config=cfg, provider=prov, registry=reg)
    rendered = RenderedReply(result=res, voice=VoicePlan(False, False, False, "", 0))
    rendered.prepare(rt, scope, Actor("user", "u_okari", "okari"), "ev2", "keqing", bubbles=True)
    assert len(rendered.items) == 2
    assert rendered.items[0].addressing == addr
    assert rendered.items[1].addressing is None

    # Enqueue & lease exposes addressing ONLY on the first command.
    with db.transaction() as conn:
        ids = rt._enqueue_outbound_in_tx(conn, conversation_id=scope.conversation_id, items=rendered.items)
    assert len(ids) == 2
    queue = DeliveryQueue(db, cfg, speech=None)
    cmd0 = queue.lease(None)
    assert cmd0 is not None and cmd0["addressing"] == addr
    cmd1 = queue.lease(None)
    assert cmd1 is not None and "addressing" not in cmd1
    db.close()


def test_windows_addressing_strip_and_verify_helpers() -> None:
    adapter_dir = str(Path(__file__).resolve().parents[1] / "adapters" / "windows_wechat")
    if adapter_dir not in sys.path:
        sys.path.insert(0, adapter_dir)
    import addressing as win_addr

    assert win_addr.strip_redundant_mentions("@lzz 记得带防晒", ["lzz"]) == "记得带防晒"
    assert win_addr.strip_redundant_mentions("＠lzz\u2005记得带防晒", ["lzz"]) == "记得带防晒"
    assert win_addr.verify_addressed_content("@lzz\u2005记得带防晒", "记得带防晒") is True
    xml_quote = "<msg><appmsg><title>@lzz\u2005记得带防晒</title><type>57</type><refermsg><svrid>1</svrid></refermsg></appmsg></msg>"
    assert win_addr.verify_addressed_content(xml_quote, "记得带防晒") is True
    assert win_addr.verify_addressed_content("完全不相关的话", "记得带防晒") is False
