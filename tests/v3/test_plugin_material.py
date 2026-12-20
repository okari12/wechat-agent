"""The first prompt is a directory. Only explicitly opened capabilities supply their data."""

import json

from .native_support import tools
from .support import ALICE, MONTH, ROOM, ask, deliver, enable_tools, visible


def prompt(rig, index=-1):
    return json.loads(rig.model.calls[index]["messages"][0]["content"])


def create(rig, day, text):
    decision = dict(MONTH, trigger=dict(MONTH["trigger"], day=day), text=text)
    ask(rig, f"create-{day}", f"每月{day}号提醒我{text}", decision)
    deliver(rig)
    return next(job for job in rig.app.jobs(ROOM, ALICE) if job.text == text)


def test_daily_chat_keeps_schedule_details_and_job_content_out_of_the_prompt(rig):
    job = create(rig, 3, "取春游物资")
    rig.model.calls.clear()
    enable_tools(rig)
    ask(rig, "hello", "你好", "你好呀")
    assert len(rig.model.calls) == 1
    assert "list" in visible(rig.app)
    assert "jobs" not in prompt(rig) and "material" not in prompt(rig)
    assert job.ref not in str(rig.model.calls) and job.text not in str(rig.model.calls)
    assert "after_minutes" not in rig.model.calls[0]["instructions"]
    assert deliver(rig).text == "你好呀"


def test_only_opened_schedule_shows_current_actors_ordered_candidates(rig):
    first = create(rig, 3, "取春游物资")
    second = create(rig, 4, "送还图书")
    rig.app.grant(ROOM, "bob", {"schedule.repeat"})
    ask(rig, "other", "每月4号提醒我发月报", MONTH, actor="bob")
    deliver(rig)
    rig.model.calls.clear()

    enable_tools(rig)
    rig.model.replies = [tools(("list", "schedule", {"action": "list"}))]
    ask(rig, "list", "查看我的提醒", "好")
    listing = deliver(rig).text
    assert listing.index(first.text) < listing.index(second.text) and "发月报" not in listing
    rig.model.calls.clear()
    rig.model.replies = [
        tools(("change", "schedule", {"action": "edit", "target": "第二条", "changes": {"day": 6}}))
    ]
    ask(rig, "change", "把第二条改到6号", "好")
    assert len(rig.model.calls) == 2
    assert "material" not in prompt(rig, 0)
    assert all(s not in str(rig.model.calls) for s in ("发月报", first.ref, second.ref))
    current, changed = rig.app.jobs(ROOM, ALICE)
    assert current == first and changed.id == second.id and changed.rule["day"] == 6
    assert len(rig.app.jobs(ROOM, "bob")) == 1


def test_direct_unopened_ref_cannot_modify_even_when_it_matches_a_current_job(rig):
    job = create(rig, 4, "送还图书")
    enable_tools(rig)
    rig.model.replies = [tools(("guess", "schedule", {"action": "cancel", "ref": job.ref}))]
    ask(rig, "guess", "取消这项", "请说明想取消的提醒。")
    assert rig.app.jobs(ROOM, ALICE) == [job]
    assert job.ref not in deliver(rig).text


def test_turning_off_schedules_while_opening_cancels_before_material_is_read(rig):
    job = create(rig, 4, "送还图书")
    rig.model.calls.clear()

    def revoke():
        rig.app.set_skill(ROOM, "schedules", enabled=False)
        return tools(("listing", "schedule", {"action": "list"}))

    enable_tools(rig)
    rid = ask(rig, "open", "查看我的提醒", revoke)
    assert len(rig.model.calls) == 1
    assert job.text not in str(rig.model.calls)
    assert rig.app.status(ROOM, ALICE, rid)["state"] == "cancelled"
    assert not rig.app.delivery.claim(ROOM, "desk")


def test_clarification_cannot_disclose_jobs_of_a_disabled_plugin(rig):
    job = create(rig, 4, "送还图书")
    rig.app.set_skill(ROOM, "schedules", enabled=False)
    enable_tools(rig)
    ask(rig, "clarification", "改一改", "你想改什么？")
    assert "which_job" not in rig.model.calls[-1]["instructions"]
    assert "schedules" not in rig.model.calls[-1]["instructions"]
    answer = deliver(rig).text
    assert job.text not in answer and job.id[:6] not in answer
