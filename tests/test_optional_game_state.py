"""Optional game state is owned by the current group and generation, never a late model answer."""
from unittest.mock import Mock

import pytest

from test_phase2_tools import _make_rt
from wechat_agent.core.tools import ToolContext
from wechat_agent.memory.service import ScopedMemory
from wechat_agent.tools.games import get_active_soup
from wechat_agent.types import Actor, LLMResponse


@pytest.fixture
def ctx(tmp_path):
    rt, _ = _make_rt(tmp_path, optional_skills=("turtle_soup",))
    room = "play@chatroom"
    rt.set_group_enabled(room, True)
    scope, *_ = rt.get_or_create_scope(conversation_id=room, is_group=True)
    with rt.db.transaction() as c:
        c.execute("INSERT INTO group_settings(scope_id,conversation_id,updated_at) VALUES (?,?,1)",
                  (scope.scope_id, room))
    context = ToolContext(scope, Actor("user", "a", "成员"), ScopedMemory(rt.db, scope), rt.db, rt.registry,
                          "llm", rt.config, Mock(), runtime=rt)
    yield context
    rt.db.close()


def play(ctx, action, **kw):
    return ctx.registry.get("turtle_soup").handler(ctx, {"action": action, **kw})


@pytest.mark.parametrize("result", ["是", "答对 [[SOUP_SOLVED]]"])
@pytest.mark.parametrize("change", ["new", "disabled", "group", "peers", "end"])
def test_stale_game_answer_is_dropped(ctx, change, result):
    assert play(ctx, "start").ok
    key = ctx.scope.scope_id

    def chat(**kwargs):
        assert not ctx.db._conn.in_transaction
        if change == "new":
            assert play(ctx, "end").ok
            assert play(ctx, "start").ok
        elif change == "end":
            assert play(ctx, "end").ok
        elif change == "disabled":
            with ctx.db.transaction() as c:
                c.execute("""UPDATE group_settings SET disabled_tools_json='["turtle_soup"]' """)
        elif change == "group":
            ctx.runtime.set_group_enabled(ctx.scope.conversation_id, False)
        else:
            ctx.runtime.allowed_peers = set()
        return LLMResponse(content=result)

    ctx.provider.chat.side_effect = chat
    outcome = play(ctx, "guess", question="有关系吗")
    assert not outcome.ok and "答对" not in outcome.display_text
    current = get_active_soup(ctx.db, key)
    if change == "end":
        assert not current
    else:
        assert current and current["rounds"] == 0


def test_unrelated_actions_cannot_create_game(ctx):
    assert not play(ctx, "other").ok
    assert not get_active_soup(ctx.db, ctx.scope.scope_id)


def test_unmarked_guess_remains_consistent_with_active_context(ctx):
    assert play(ctx, "start").ok
    ctx.provider.chat.return_value = LLMResponse(content="不是。")
    assert play(ctx, "guess", question="是吗").ok
    game = get_active_soup(ctx.db, ctx.scope.scope_id)
    assert game["rounds"] == 1
    context = ctx.registry.get("turtle_soup").active_context(ctx.db, ctx.scope.scope_id)
    assert game["truth"] not in context.content


def test_model_requested_write_blocked_if_peer_removed_since_planning(ctx):
    from wechat_agent.types import ToolCall

    rt = ctx.runtime
    def response(**kw):
        rt.allowed_peers = set()
        return LLMResponse(tool_calls=(ToolCall(call_id="a", name="save_quote", arguments={"content": "拒绝"}),))

    rt.agent_loop._provider.chat = Mock(side_effect=response)
    result = rt.agent_loop.run(scope=ctx.scope, actor=ctx.actor, memory=ctx.memory, instructions="test",
                               messages=[{"role": "user", "content": "记录"}],
                               persisted_user_message={"role": "user", "content": "记录"},
                               mounted_tools=frozenset({"save_quote"}))
    assert not result.tool_traces[0].executed
    with ctx.db.read() as c:
        assert not c.execute("SELECT 1 FROM group_quotes").fetchone()
