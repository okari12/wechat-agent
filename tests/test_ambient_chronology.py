"""Regression tests ensuring ambient group history never leaks future messages before current event."""

from __future__ import annotations

from pathlib import Path

from wechat_agent.memory.context import ContextBuilder
from wechat_agent.memory.service import ScopedHistory, ScopedMemory
from wechat_agent.storage.db import Database
from wechat_agent.types import Actor, InboundEvent, Scope


def test_load_recent_ambient_excludes_messages_after_current_event(tmp_path: Path) -> None:
    db = Database(tmp_path / "ambient_order.db")
    scope = Scope("group", "group:g1@chatroom", "g1@chatroom", display_name="1615")
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO scopes(scope_id, scope_type, conversation_id, display_name, enabled, updated_at) "
            "VALUES (?, 'group', ?, '1615', 1, 1000.0)",
            (scope.scope_id, scope.conversation_id),
        )
        for eid, ts, text in (
            ("e1", 1000.0, "来深圳"),
            ("e2", 1004.0, "请给我写一封信吧"),
            ("e3", 1008.0, "眼睛尿尿了"),
            ("e4", 1016.0, "眼睛尿尿了"),
        ):
            conn.execute(
                "INSERT INTO normalized_messages(event_id, scope_id, server_msg_id, sender_id, sender_name, "
                "is_bot, msg_type, content, source_time, created_at) "
                "VALUES (?, ?, ?, 'u1', 'zers', 0, 'text', ?, ?, ?)",
                (eid, scope.scope_id, eid, text, ts, ts),
            )
            conn.execute(
                "INSERT INTO group_messages(scope_id, event_id, sender_id, sender_name, content, is_bot, created_at) "
                "VALUES (?, ?, 'u1', 'zers', ?, 0, ?)",
                (scope.scope_id, eid, text, ts),
            )

    history = ScopedHistory(db, scope)
    ambient = history.load_recent_ambient(exclude_event_id="e2", before_time=1004.0, strict_before=True, limit=20)
    assert [r["event_id"] for r in ambient] == ["e1"]

    # Also verify ContextBuilder builds ambient strictly before e2.
    cb = ContextBuilder(Path(__file__).resolve().parents[1] / "personas")
    built = cb.build_context(
        scope=scope,
        actor=Actor("user", "u1", "zers"),
        event=InboundEvent("e2", "g1@chatroom", True, "u1", "zers", "请给我写一封信吧", True, source_time=1004.0),
        persona_name="keqing",
        memory=ScopedMemory(db, scope),
        history=history,
    )
    ambient_msgs = [str(m.get("content") or "") for m in built.messages[:-1]]
    assert any("来深圳" in m for m in ambient_msgs)
    assert all("眼睛尿尿了" not in m for m in ambient_msgs)
    db.close()
