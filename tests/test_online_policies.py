"""Online changes go through the running agent's policy and budget services."""
import json
from datetime import datetime

import pytest

from console_fixtures import panel
from wechat_agent.billing import BEIJING, YUAN, BudgetExceeded
from wechat_agent.console.server import Conflict, PublicError
from wechat_agent.core.tools import get_disabled_tools
from wechat_agent.memory.service import ScopedMemory
from wechat_agent.types import Scope

A = "group:a@chatroom"
B = "group:b@chatroom"
DM = "dm:charlie"


def room(panel, key=A):
    return panel.dispatch("room", {"scope":key})


def update(panel, key=A, **values):
    return panel.dispatch("room", dict(scope=key, revision=room(panel, key)["revision"], changes=values))


def test_live_group_updates_are_scoped_verified_and_dont_send_chat_messages(panel):
    rt = panel.rt
    before = room(panel)
    assert before["enabled"] and not before["voice"]["all"]
    assert not room(panel, B)["enabled"]
    data = update(panel, persona="sample", input=False, output=False, all=True, auto_url_summary=True,
                  proactive_enabled=True, free_reply=True, chime_enabled=True, cooldown_s=4.5,
                  hourly_cap=32, digest_time="08:30", reminder_user_limit=4, reminder_group_limit=18,
                  auto_memory_user_limit=6, features={"read_url":False,"web_search":False})
    assert data == room(panel)
    assert data["persona"] == "sample"
    assert not data["voice"]["input"] and not data["voice"]["output"] and data["voice"]["all"]
    for k in ("input", "output", "all"):
        assert rt.speech.enabled(A, k) == (k=="all")
    assert rt.speech.enabled(B, "input") and not rt.speech.enabled(B, "all")
    assert rt._group_settings(A)["cooldown_s"] == 4.5 and rt._group_settings(A)["digest_time"] == "08:30"
    assert len(get_disabled_tools(rt.db, Scope("group", A, "a@chatroom"))) == 2
    assert not rt._group_settings(B)
    assert data["group"]["auto_url_summary"] and data["group"]["free_reply"]
    assert update(panel, features={"web_search":True})["features"]["web_search"]["enabled"]
    with pytest.raises(Conflict):
        panel.dispatch("room", dict(scope=A, revision=before["revision"], changes={"enabled":False}))
    assert update(panel, enabled=False)["enabled"] is False and not rt.is_group_enabled("a@chatroom")
    assert update(panel, B, enabled=True)["enabled"] and rt.enabled_group_ids() == ["b@chatroom"]
    assert rt.poll_next_outbound(0) is None and not rt.provider.called


def test_member_heartbeat_does_not_invalidate_settings_but_slash_command_does(panel):
    before = room(panel)
    panel.rt.sync_heartbeat(startup=False, groups=[dict(id="a@chatroom", name="Renamed", memberCount=46)])
    assert room(panel)["revision"] == before["revision"]
    panel.rt.set_group_enabled("a@chatroom", False)
    with pytest.raises(Conflict):
        panel.dispatch("room", dict(scope=A, revision=before["revision"], changes={"input":False}))


@pytest.mark.parametrize("bad", [
    {"enabled":"1"}, {"auto_url_summary":0}, {"daily":-3}, {"hourly_cap":9000},
    {"cooldown_s":float("nan")}, {"reminder_user_limit":True}, {"digest_time":"25:09"}, {"input":"开"},
    {"features":{"upgrade_feature":True}}, {"features":{"memory":"false"}}, {"control":"shutdown"},
    {"persona":"../other"}, {"admin":True}, {"features":{"turtle_soup":True}}
])
def test_rejects_unknown_tools_bad_values_and_rolls_back_whole_form(panel, bad):
    before = room(panel)
    with pytest.raises(PublicError):
        update(panel, **dict(dict(persona="sample", output=False), **bad))
    assert room(panel) == before


def test_direct_message_controls_cannot_enable_other_chats_or_group_tools(panel):
    assert update(panel, DM, persona="sample", output=False)["persona"] == "sample"
    for bad in ({"all":True}, {"enabled":False}, {"hourly_cap":22}, {"free_reply":True}):
        with pytest.raises(PublicError):
            update(panel, DM, **bad)
    with pytest.raises(PublicError):
        room(panel, "group:missing")
    assert room(panel)["persona"] == "assistant"
    assert panel.rt.speech.enabled(A, "output")


def test_permissions_require_exact_member_in_selected_group_and_current_revision(panel):
    rt = panel.rt
    ScopedMemory(rt.db, Scope("group", A, "a@chatroom")).record_member("alice", "Alice")
    ScopedMemory(rt.db, Scope("group", B, "b@chatroom")).record_member("bob", "Alice")
    args = dict(scope=A)
    view = panel.dispatch("permissions", args)
    assert "alice" in view["members"] and "bob" not in view["members"]
    assert "private-admin" not in json.dumps(view)
    grant = dict(scope=A, grant=True, capability="group_mod", user="alice", revision=view["revision"])
    for bad in (dict(user="bob"), dict(user="Alice"), dict(scope=DM), dict(capability="admin"),
                dict(grant="1"), dict(capability="tool:missing")):
        with pytest.raises(PublicError):
            panel.dispatch("grant", dict(grant, **bad))
    updated = panel.dispatch("grant", grant)
    assert "group_mod" in rt._load_member_capabilities(A, "alice")
    assert not rt._load_member_capabilities(B, "alice")
    with pytest.raises(Conflict):
        panel.dispatch("grant", grant)
    panel.dispatch("grant", dict(grant, grant=False, revision=updated["revision"]))
    assert not rt._load_member_capabilities(A, "alice")


def test_live_budget_is_used_by_original_billing_survives_reopen_and_can_reset(panel):
    from wechat_agent.console.panel import OnlinePanel
    from wechat_agent.billing import Billing
    rt = panel.rt
    saved = rt.billing
    prior = panel.dispatch("budget", {})
    assert prior["daily"] == "5" and prior["monthly"] == "50"
    data = dict(revision=prior["revision"], daily="6.5", monthly="50", groups={A:{"daily":"0.125"}})
    view = panel.dispatch("budget", data)
    assert view["daily"] == "6.5" and view["overridden"]
    assert rt.billing is saved and rt.speech.billing is saved
    rt.billing.notify = None
    with rt.billing.scope(A):
        with pytest.raises(BudgetExceeded):
            rt.billing.reserve("chat", "m", 126000000, datetime.now(BEIJING))
    assert rt.billing.limits[A][0] == 125000000 and B not in rt.billing.limits
    with pytest.raises(Conflict):
        panel.dispatch("budget", data)
    rt.billing = Billing(rt.db, rt.config)
    assert OnlinePanel(rt).dispatch("budget", {}) == view
    assert rt.billing.limits[A][0] == 125000000
    assert panel.dispatch("budget", dict(revision=view["revision"], reset=True)) == prior
    assert rt.billing.limits == {"":(5*YUAN, 50*YUAN)}


@pytest.mark.parametrize("bad", [
    dict(daily="-1"),dict(monthly="NaN"),dict(daily="1e9"),dict(groups={DM:{"monthly":"3"}}),
    dict(groups={A:{"daily":True}}),dict(groups={"group:missing":{"daily":"1"}}),dict(reset=1),
])
def test_budget_invalid_inputs_never_partially_apply(panel,bad):
    prior = panel.dispatch("budget", {})
    request = dict(daily="0", monthly="1", groups={}, revision=prior["revision"])
    with pytest.raises(PublicError):
        panel.dispatch("budget", dict(request, **bad))
    assert panel.dispatch("budget", {}) == prior


def test_budget_report_read_only_rejects_arbitrary_commands(panel):
    report = panel.dispatch("report", {"period":"本月", "by":"会话"})
    assert "标价合计" in report["text"]
    assert "private-" not in report["text"]
    with pytest.raises(PublicError):
        panel.dispatch("report", {"period":"/开群"})


def test_compatible_budget_preserves_configured_unsynced_limits_and_blocks_forbidden_controls(panel):
    from dataclasses import replace
    from wechat_agent.billing import Billing
    rt = panel.rt
    rt.config = replace(rt.config, group_budgets=json.dumps({"other@chatroom":{"monthly":"75"}}))
    rt.billing = Billing(rt.db, rt.config)
    data = panel.dispatch("budget", {})
    assert "other" not in json.dumps(data)
    result = panel.dispatch("budget", dict(revision=data["revision"], daily="8", monthly="88", groups={}))
    assert result["daily"] == "8"
    assert rt.billing.limits["group:other@chatroom"][1] == 75*YUAN
    assert rt.billing.limits[""][0] == 8*YUAN


def test_stale_concurrent_writes_cannot_overwrite_another_change(panel):
    from concurrent.futures import ThreadPoolExecutor
    snapshot = room(panel)
    first = dict(scope=A, revision=snapshot["revision"], changes={"chime_enabled":True})
    second = dict(first, changes={"proactive_enabled":True})
    with ThreadPoolExecutor(max_workers=2) as workers:
        writes = [workers.submit(panel.dispatch, "room", v) for v in (first, second)]
    assert sum(isinstance(w.exception(), Conflict) for w in writes) == 1
    values = room(panel)["group"]
    assert values["chime_enabled"] != values["proactive_enabled"]
