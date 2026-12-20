"""Only a member's chosen field can cross two explicitly enabled scopes."""
import pytest

from wechat_agent.v3.contracts import Message, Rejected, Scope

from .support import ALICE, ROOM, ask
from .test_conversation import chat
from .test_memory import OTHER, remember


def pair(rig, value="以后叫我小周，平时我喜欢喝茶"):
    rig.app.configure(OTHER, enabled=True)
    for scope in (ROOM, OTHER):
        rig.app.receive(scope, Message("seen", ALICE, "在", rig.now[0]-200, author="小周"))
    remember(rig, text=value)
    return rig.app.memories(ROOM, ALICE)[0]["ref"]


def allow(app):
    for scope in (ROOM, OTHER):
        app.allow_profile(scope, enabled=True)


def publish(app, ref, **kw):
    options = {"field": "nickname", "value": "小周", "revision": 0, **kw}
    return app.share_preference(ROOM, OTHER, ALICE, ref, **options)


def test_denied_by_default_and_no_model_access_to_source_metadata(rig):
    ref = pair(rig)
    with pytest.raises(Rejected):
        publish(rig.app, ref)
    rig.app.allow_profile(OTHER, enabled=True)
    with pytest.raises(Rejected):
        publish(rig.app, ref)
    allow(rig.app)
    assert publish(rig.app, ref) == 1
    data = chat(rig, "q", "你好", scope=OTHER)
    assert data["profile"] == {"nickname": "小周"}
    assert all(x not in str(data) for x in (ref, "喝茶", ROOM.key, ALICE))
    assert not rig.app.shared_profile(OTHER, "bob") and not rig.app.shared_profile(ROOM, ALICE)
    assert not rig.app.memories(OTHER, ALICE)
    assert len(rig.model.calls) == 1 and not rig.model.calls[0]["tools"]


@pytest.mark.parametrize("change", [
    {"field": "voice"}, {"field": "group"}, {"field": "language", "value": "喝茶"},
    {"field": "nickname", "value": "虚构"}, {"revision": True}, {"value": "以后叫我小周，平时我喜欢喝茶"},
])
def test_persona_general_facts_and_inferred_names_cannot_cross(rig, change):
    ref = pair(rig)
    allow(rig.app)
    with pytest.raises(Rejected):
        publish(rig.app, ref, **change)
    assert not rig.app.shared_profile(OTHER, ALICE)


def test_scope_kind_identity_and_presence_are_not_inferred_from_alias(rig):
    ref = pair(rig)
    allow(rig.app)
    for target in (ROOM, Scope("another", "group", "b"), Scope("account", "dm", "b"),
                   Scope("account", "group", "third")):
        rig.app.configure(target, enabled=True)
        if target.kind == "group":
            rig.app.allow_profile(target, enabled=True)
        rig.app.receive(target, Message("fake", "bob", "小周", rig.now[0], author="小周"))
        with pytest.raises(Rejected):
            rig.app.share_preference(ROOM, target, ALICE, ref, field="nickname", value="小周", revision=0)
    with pytest.raises(Rejected):
        rig.app.share_preference(ROOM, OTHER, "bob", ref, field="nickname", value="小周", revision=0)


@pytest.mark.parametrize("action", ["withdraw", "forget", "exclude", "disable_source", "disable_target", "off"])
def test_revocation_invalidates_in_flight_response_and_never_resurrects(rig, action):
    ref = pair(rig)
    allow(rig.app)
    publish(rig.app, ref)
    chat(rig, "q", "你好", response="你好，小周", scope=OTHER)
    packet = rig.app.delivery.claim(OTHER, "desk")
    if action == "withdraw":
        with pytest.raises(Rejected):
            rig.app.withdraw_preference(OTHER, ALICE, "nickname", revision=0)
        rig.app.withdraw_preference(OTHER, ALICE, "nickname", revision=1)
    elif action == "forget":
        ask(rig, "remove", "忘掉称呼", {"action": "forget", "ref": ref})
    elif action == "exclude":
        rig.app.exclude(ROOM, "p")
    elif action == "off":
        rig.app.allow_profile(ROOM, enabled=False)
        allow(rig.app)
    else:
        scope = ROOM if action == "disable_source" else OTHER
        rig.app.configure(scope, enabled=False)
        rig.app.configure(scope, enabled=True)
        allow(rig.app)
    assert not rig.app.shared_profile(OTHER, ALICE)
    assert not rig.app.delivery.begin(OTHER, "desk", packet.attempt)
    assert not rig.reopen().shared_profile(OTHER, ALICE)
    assert not rig.app.delivery.claim(OTHER, "desk")


def test_member_can_reenable_only_with_latest_revision_after_withdrawal(rig):
    ref = pair(rig)
    allow(rig.app)
    publish(rig.app, ref)
    assert rig.app.withdraw_preference(OTHER, ALICE, "nickname", revision=1) == 2
    state = rig.app.profile_revisions(OTHER, ALICE)
    assert state == {"nickname": 2}
    with pytest.raises(Rejected):
        publish(rig.app, ref, revision=1)
    assert publish(rig.app, ref, revision=state["nickname"]) == 3
    assert rig.app.shared_profile(OTHER, ALICE) == {"nickname": "小周"}
    assert rig.app.profile_revisions(OTHER, "bob") == {}
