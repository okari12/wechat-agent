"""Group opt-ins cover normal members, not administrative roles or other rooms."""
import sqlite3

import pytest

from test_feature_boundaries import ROOM, SCOPE, ask, member_call
from test_session_hooks import make
from wechat_agent.core.scheduler import fire_due_reminders


def access(rt, permission, *, enabled=True):
    with rt.db.transaction() as c:
        if enabled:
            c.execute("INSERT INTO group_member_access(scope_id,permission) VALUES(?,?)", (SCOPE, permission))
        else:
            c.execute("DELETE FROM group_member_access WHERE scope_id=? AND permission=?", (SCOPE, permission))


def test_preset_switch_is_local_manual_and_revocable(make):
    rt = make()
    other = "another@chatroom"
    for room in (ROOM, other):
        rt.set_group_enabled(room, True)
    assert "超级管理员" in ask(rt, "closed", "/人设").reply_text
    access(rt, "persona")
    assert "当前人设" in ask(rt, "view", "/人设").reply_text
    assert "未找到" in ask(rt, "unsafe", "/人设 ../custom").reply_text
    assert "切换" in ask(rt, "switch", "/人设 刻晴", who="new-member").reply_text
    assert "当前人设：keqing" in ask(rt, "read", "/人设").reply_text
    assert "超级管理员" in ask(rt, "other", "/人设 klee", room=other).reply_text
    assert "超级管理员" in ask(rt, "assign", "/赋权 bob 群小管").reply_text
    assert "/人设" in ask(rt, "menu", "/帮助").reply_text
    assert not rt.provider.chat.called
    result = member_call(rt, "persona", {"name": "klee"}, prompt="改人设", key="model")
    assert not result.tool_traces[0].executed
    assert "当前人设：keqing" in ask(rt, "unchanged", "/人设").reply_text
    access(rt, "persona", enabled=False)
    assert "超级管理员" in ask(rt, "after", "/人设").reply_text
    assert "/人设" not in ask(rt, "no-menu", "/帮助").reply_text
    with pytest.raises(sqlite3.IntegrityError):
        access(rt, "group_mod")


def test_group_recurring_reminders_obey_limits_and_recheck_before_firing(make):
    rt = make()
    rt.set_group_enabled(ROOM, True)
    rt.set_group_enabled("other@chatroom", True)
    access(rt, "repeat_reminder")
    assert "超级管理员" in ask(rt, "separate", "/人设").reply_text
    assert "权限" in ask(rt, "other", "/提醒 每天 09:00 签到", room="other@chatroom").reply_text
    # Never tell the model to unconditionally reject a supported group request.
    assert "仅可设一次性提醒" not in rt.registry.get("reminder").description
    args = dict(action="add", when="每个月4号", content="发月报")
    request = member_call(rt, "reminder", args, prompt="每个月4号提醒发月报", key="create")
    assert request.tool_traces[0].ok
    with rt.db.transaction() as c:
        due = c.execute("SELECT trigger_at FROM reminders WHERE scope_id=?", (SCOPE,)).fetchone()[0]
        c.execute("INSERT INTO group_settings(scope_id,conversation_id,reminder_user_limit,updated_at)"
                  " VALUES(?,?,1,0) ON CONFLICT(scope_id) DO UPDATE SET reminder_user_limit=1", (SCOPE, ROOM))
    assert "上限" in ask(rt, "over", "/提醒 每天 09:00 签到").reply_text
    access(rt, "repeat_reminder", enabled=False)
    assert not fire_due_reminders(rt.db, now=due)
    access(rt, "repeat_reminder")
    assert len(fire_due_reminders(rt.db, now=due)) == 1
    assert not fire_due_reminders(rt.db, now=due)
    assert not rt._load_member_capabilities(SCOPE, "bob")
