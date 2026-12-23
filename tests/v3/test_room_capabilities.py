"""Two layers of permissions, using the live intake path and a temporary SQLite store."""

import json
from dataclasses import replace

import pytest

from wechat_agent.v3.app import Message, Scope
from wechat_agent.v3.console import management
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.persistence.storage import (
    capabilities,
    grant_version,
    overrides,
    policy,
)
from wechat_agent.v3.policy import features

from .native_support import names, tools
from .support import ALICE, MONTH, ROOM, deliver

NEW = "group-member"
OTHER = Scope(ROOM.account, "group", "other")
DM = Scope(ROOM.account, "dm", NEW)


def say(r, actor=NEW, key="live", text="你好", *, ask=False):
    return r.app.receive(ROOM, Message(key, actor, text, r.now[0], ask))


def effective(r, who=NEW, scope=ROOM):
    with r.app.store.read() as db:
        return capabilities(db, scope.key, who)


def test_default_group_member_never_receives_expensive_or_administrative_grants(trial):
    for skill in ("files", "sandbox", "hosted_image", "illustrations", "grounded_memory"):
        trial.app.set_skill(ROOM, skill, enabled=True)
    trial.app.set_media(ROOM, enabled=True)
    trial.app.set_web(ROOM, enabled=True, browser=True, search=True)
    trial.app.set_video(ROOM, enabled=True)
    assert not effective(trial)
    assert say(trial) is None
    assert effective(trial) == {
        "chat.reply", "memory.personal", "schedule.personal", "schedule.repeat",
        "history.read", "media.read", "files.read", "links.read", "web.search", "links.media",
    }
    protected = {"schedule.agent", "schedule.report", "links.render", "mcp.write", "sandbox.run",
                 "images.create", "hosted.image", "memory.manage", "quotes.manage", "schedule.watch"}
    with trial.app.store.read() as db:
        assert overrides(db, ROOM.key, NEW) == (set(), set())
        assert not grant_version(db, ROOM.key, NEW)
    trial.app.grant(ROOM, NEW, protected)
    assert protected <= effective(trial)
    trial.app.set_skill(ROOM, "sandbox", enabled=False)
    trial.app.set_skill(ROOM, "shares", enabled=False)
    trial.app.set_skill(ROOM, "search", enabled=False)
    trial.app.set_media(ROOM, enabled=False)
    assert effective(trial).isdisjoint({"links.render", "links.read", "links.media", "web.search", "sandbox.run", "media.read"})
    trial.app.set_skill(ROOM, "shares", enabled=True)
    assert "links.render" in effective(trial)
    trial.app.grant(ROOM, NEW, set())
    assert effective(trial).isdisjoint(protected)
    trial.app.configure(ROOM, enabled=False)
    assert not effective(trial)


def test_identity_and_defaults_do_not_cross_a_room_dm_backfill_or_system_boundary(trial):
    trial.app.configure(OTHER, enabled=True)
    trial.app.configure(DM, enabled=True)
    trial.app.set_web(DM, enabled=True, search=True)
    assert say(trial) is None and "web.search" in effective(trial)
    assert not effective(trial, scope=OTHER) and not effective(trial, ALICE, DM)
    assert effective(trial, scope=DM) == features.PERSONAL
    trial.app.backfill(OTHER, [Message("old", NEW, "过去的群聊", trial.now[0])])
    assert not effective(trial, scope=OTHER)
    for actor in (ROOM.account, "notify@all"):
        with pytest.raises(Rejected, match="invalid_grants"):
            trial.app.grant(ROOM, actor, {"web.search"})
        assert not effective(trial, actor)
    trial.app.exclude(ROOM, "live")
    assert not effective(trial)


def test_denial_wins_and_survives_grant_edits_room_toggles_and_restart(trial):
    say(trial)
    deny = {"links.read", "history.read", "schedule.repeat", "links.render", "memory.personal"}
    trial.app.set_web(ROOM, enabled=True, browser=True, search=True)
    trial.app.grant(ROOM, NEW, deny, denied=deny)
    assert not effective(trial) & deny
    trial.app.set_skill(ROOM, "archive", enabled=False)
    trial.app.grant(ROOM, NEW, {"links.render", "history.read"})
    trial.app = trial.reopen()
    trial.app.set_skill(ROOM, "archive", enabled=True)
    assert not effective(trial) & deny
    with trial.app.store.write() as db:
        management.track_changes(db)
        row = policy(db, ROOM.key)
        who = next(m for m in management.members(db, row, {})["members"] if m["actor"] == NEW)
        assert set(who["explicit_denials"]) == deny
        assert set(who["explicit_grants"]) == {"links.render", "history.read"}
        management._grant(db, row, {"actor": NEW, "capabilities": [], "denied": []})
        assert overrides(db, ROOM.key, NEW) == (set(), set())
    assert deny - {"links.render"} <= effective(trial) and "links.render" not in effective(trial)


def test_migrate_positive_grants_and_full_revocation_without_fabricating_new_denials(trial):
    say(trial)
    with trial.app.store.write() as db:
        db.execute("DROP TABLE member_denials")
        db.execute("INSERT INTO members VALUES(?,?,?)", (ROOM.key, "revoked", 3))
        db.execute("INSERT INTO members VALUES(?,?,?)", (ROOM.key, "known", 0))
        before = list(map(tuple, db.execute("SELECT * FROM grants ORDER BY 1,2,3")))
    trial.app = trial.reopen()
    with trial.app.store.read() as db:
        assert list(map(tuple, db.execute("SELECT * FROM grants ORDER BY 1,2,3"))) == before
        assert overrides(db, ROOM.key, "revoked")[1] == features.INHERITED
    assert "history.read" in effective(trial, "known") and "web.search" in effective(trial)
    assert effective(trial, "revoked").isdisjoint(features.INHERITED)
    trial.app.grant(ROOM, "revoked", set(), denied=set())
    trial.app = trial.reopen()
    assert "web.search" in effective(trial, "revoked")


def test_recurring_member_default_never_overrides_quota_or_revocation(trial):
    trial.app.native_read = replace(trial.app.native_read, actions=True)
    trial.app.set_schedule_policy(ROOM, per_scope=3, per_member=1, min_interval=15)
    for i, topic in enumerate(("月报", "总结")):
        trial.model.replies = [tools(("job", "schedule", dict(MONTH, text="发" + topic))), "收到"]
        rid = say(trial, key=f"m{i}", text=f"每月4号提醒发{topic}", ask=True)
        assert rid and trial.app.work_one() == rid
        assert ("已设置" in deliver(trial).text) == (i == 0)
    assert trial.app.status(ROOM, NEW, rid)["reason"] == "schedule_limit"
    job, = trial.app.jobs(ROOM, NEW)
    assert job.state == "active"
    trial.app.grant(ROOM, NEW, {"schedule.repeat"}, denied={"schedule.repeat"})
    assert trial.app.jobs(ROOM, NEW)[0].state == "paused"
    trial.app.set_group_access(ROOM, repeat_reminders=True)
    assert "schedule.repeat" not in effective(trial)


def test_denied_preference_and_network_never_reach_first_turn(trial):
    trial.app.set_group_access(ROOM, defaults={"video_delivery": "body"})
    trial.app.set_skill(ROOM, "grounded_memory", enabled=True)
    trial.app.native_read = replace(trial.app.native_read, actions=True)
    trial.app.grant(ROOM, NEW, set(), denied={"links.read", "web.search", "memory.personal"})
    trial.model.replies = ["等你发来更多线索。"]
    assert say(trial, text="你能做什么", ask=True) == trial.app.work_one()
    call, = trial.model.calls
    assert names(call).isdisjoint({"web_search", "web_fetch", "memory"})
    assert "video_delivery" not in json.loads(call["messages"][0]["content"])["style"]


def test_muted_member_cannot_trigger_dialogue_persona_or_automatic_share(trial):
    trial.app.set_web(ROOM, enabled=True, auto=True, search=True)
    trial.app.set_group_access(ROOM, personas={"阿明": {"style": "简洁"}})
    trial.app.grant(ROOM, NEW, {"chat.reply"}, denied={"chat.reply"})
    assert say(trial, ask=True) is None
    assert say(trial, key="role", text="/人设 阿明") is None
    assert say(trial, key="automatic", text="https://example.org/1") is None
    assert trial.app.persona(ROOM)["name"] != "阿明" and not trial.app.work_one()
    assert not trial.model.calls and not trial.web.calls and not trial.app.delivery.claim(ROOM, "desk")
    with trial.app.store.read() as db:
        assert db.execute("SELECT count(*) FROM events WHERE s=? AND actor=?", (ROOM.key, NEW)).fetchone()[0] == 3


def test_legacy_panel_snapshot_cannot_lift_an_explicit_denial_or_mute_a_member(trial):
    say(trial)
    trial.app.grant(ROOM, NEW, {"links.read"}, denied={"links.read"})
    with trial.app.store.write() as db:
        management.track_changes(db)
        row = policy(db, ROOM.key)
        management._grant(db, row, {"actor": NEW, "capabilities": ["links.read", "history.read"]})
        assert "links.read" in overrides(db, ROOM.key, NEW)[1]
    assert "links.read" not in effective(trial) and "history.read" in effective(trial)
    assert features.PERSONAL <= effective(trial)


def test_auto_share_cache_hit_rechecks_new_member_denial(trial):
    from .native_support import ARTICLE

    r = trial
    r.app.set_web(ROOM, enabled=True, auto=True)
    r.web.pages = [ARTICLE]
    r.model.replies = ["活动在周五。"]
    rid = say(r, text=ARTICLE.url)
    assert rid and r.app.work_one(lane="share") == rid and deliver(r).kind == "text"
    with r.app.store.read() as db:
        assert db.execute("SELECT 1 FROM share_cache WHERE s=?", (ROOM.key,)).fetchone()
    r.app.grant(ROOM, NEW, set(), denied={"links.read"})
    assert not say(r, key="again", text=ARTICLE.url) and not r.app.work_one(lane="share")
    assert len(r.web.calls) == 1 and not r.model.calls and not r.app.delivery.claim(ROOM, "desk")
