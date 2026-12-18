import json

import pytest

from wechat_agent.v3.contracts import Message, Rejected
from .support import ALICE, MONTH, ROOM, WEEK, ask, deliver


def intent(rig):
    return json.loads(rig.model.calls[-1]["messages"][0]["content"])


def test_optional_daily_skill_same_result_after_restart_no_mount_after_disable(rig):
    app = rig.app
    assert app.skill_settings(ROOM)["fortune"] is False
    ask(rig, "off", "运势", {"action": "fortune"})
    assert "fortune" not in intent(rig)["allowed"]
    deliver(rig)
    app.set_skill(ROOM, "fortune", enabled=True)
    ask(rig, "a", "我的运势怎么样", {"action": "fortune"})
    first = deliver(rig).text
    assert "娱乐" in first
    rig.app = rig.reopen()
    ask(rig, "b", "今天运气", {"action": "fortune"})
    assert deliver(rig).text == first
    rig.app.set_skill(ROOM, "fortune", enabled=False)
    ask(rig, "c", "运势", {"action": "open_skill", "name": "fortune"})
    assert "fortune" not in intent(rig)["allowed"]
    assert first != deliver(rig).text
    assert "soup" not in rig.app.skill_settings(ROOM)
    with pytest.raises(Rejected):
        rig.app.set_skill(ROOM, "unknown", enabled=True)


def test_disable_personal_memory_hides_material_but_preserves_it_on_disk(rig):
    ask(rig, "one", "请记住我偏爱绿色", {"action": "remember", "text": "我偏爱绿色"})
    deliver(rig)
    rig.app.set_skill(ROOM, "memory", enabled=False)
    rig.model.replies = [{"action": "answer"}, {"text": "你好"}]
    rig.app.receive(ROOM, Message("q", ALICE, "我的偏好是？", rig.now[0], True))
    rig.app.work_one()
    assert "我偏爱绿色" not in str(rig.model.calls[-2:])
    assert rig.app.memories(ROOM, ALICE)


def test_report_revocation_pauses_only_report_schedules_and_blocks_delayed_work(rig):
    ask(rig, "one", "发月报", MONTH)
    deliver(rig)
    ask(rig, "week", "发周报", WEEK)
    deliver(rig)
    rig.app.set_skill(ROOM, "group_insights", enabled=False)
    jobs = rig.app.jobs(ROOM, ALICE)
    assert {j.text: j.state for j in jobs} == {"发月报": "active", "": "paused"}
    with pytest.raises(Rejected):
        rig.app.preview(ROOM, ALICE, WEEK)
    rig.app.set_skill(ROOM, "schedules", enabled=False)
    assert all(j.state == "paused" for j in rig.app.jobs(ROOM, ALICE))
    rig.now[0] = max(j.next_at for j in jobs)
    assert rig.app.register_due() == 0
    ask(rig, "list", "查看提醒", {"action": "list"})
    data = intent(rig)
    assert "list" not in data["allowed"] and not data["jobs"]
    assert "发月报" not in deliver(rig).text
    rig.app.set_skill(ROOM, "schedules", enabled=True)
    assert all(j.state == "paused" for j in rig.app.jobs(ROOM, ALICE))


def test_disable_between_decision_and_commit_prevents_any_write(rig):
    def change():
        rig.app.set_skill(ROOM, "schedules", enabled=False)
        return MONTH
    run = ask(rig, "r", "发月报", change)
    assert rig.app.status(ROOM, ALICE, run)["state"] == "cancelled"
    assert not rig.app.jobs(ROOM, ALICE)
    assert not rig.app.delivery.claim(ROOM, "desk")


def test_disabled_automatic_shares_cannot_use_cache_or_ordinary_dialogue(rig):
    from .test_shares import Reader
    rig.app.web = Reader()
    rig.app.set_web(ROOM, enabled=True, auto=True)
    rig.app.set_skill(ROOM, "shares", enabled=False)
    assert not rig.app.receive(ROOM, Message("a", "bob", "https://reading.example/", rig.now[0]))
    assert not rig.app.work_one() and not rig.app.web.calls


def test_group_notes_not_visible_through_personal_memory_when_disabled(rig):
    rig.app.grant(ROOM, ALICE, {"memory.manage"})
    ask(rig, "m", "请记住我们周三复盘", {"action": "pin", "text": "我们周三复盘"})
    deliver(rig)
    rig.app.set_skill(ROOM, "group_notes", enabled=False)
    ask(rig, "get", "查看共同记录", {"action": "memories", "shared": True})
    assert "我们周三复盘" not in deliver(rig).text


@pytest.mark.parametrize("change", ["insights", "role", "unrelated_grant", "schedules", "revoke"])
def test_fixed_reminder_pending_depends_only_on_its_grants_and_plan(rig, change):
    app = rig.app
    ask(rig, "one", "发月报", MONTH)
    deliver(rig)
    job, = app.jobs(ROOM, ALICE)
    rig.now[0] = job.next_at
    assert app.register_due() == 1
    if change == "role":
        app.set_persona(ROOM, name="助手", style="简短")
    elif change in ("insights", "schedules"):
        app.set_skill(ROOM, "group_insights" if change == "insights" else change, enabled=False)
    else:
        app.grant(ROOM, ALICE, set() if change == "revoke" else {"schedule.repeat"})
    if change in ("revoke", "schedules"):
        assert not app.delivery.claim(ROOM, "desk")
    else:
        assert "发月报" in deliver(rig).text
