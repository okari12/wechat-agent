"""The old action decoder cannot create reminders without a matching, current delegation."""

from dataclasses import replace

import pytest

from .native_support import last_tool, names, receive, run, tools
from .support import ALICE, MONTH, ROOM, WEEK, ask, deliver


@pytest.mark.parametrize(
    "prompt,order",
    [
        ("发月报", MONTH),
        ("发周报", WEEK),
        ("不要提醒我发月报", MONTH),
        (
            "今天消息超过500条就总结一次",
            {"action": "create", "trigger": {"kind": "condition", "messages_gt": 500}, "period": "today"},
        ),
        ("翻译：每月4号提醒我发月报", MONTH),
        ("他说明天发月报", MONTH),
        ("提醒的样例是“每月4号提醒我发月报”", MONTH),
        ("你好", WEEK),
        ("每周五上午十点发本群周报长图", WEEK),
        ("查看招聘信息", {"action": "create", "trigger": {"kind": "event", "topic": "招聘信息"}}),
        ("不要再监听招聘信息了", {"action": "create", "trigger": {"kind": "event", "topic": "招聘信息"}}),
        (
            "今天有500条消息了吗",
            {"action": "create", "trigger": {"kind": "condition", "messages_gt": 500}, "period": "today"},
        ),
    ],
)
def test_legacy_selection_does_not_grant_creation(rig, prompt, order):
    rig.app.grant(ROOM, ALICE, {"history.read", "schedule.repeat", "schedule.report", "schedule.watch"})
    ask(rig, "new", prompt, order)
    assert not rig.app.jobs(ROOM, ALICE) and "已设置" not in deliver(rig).text


@pytest.mark.parametrize(
    "ending",
    [
        "，暂时先不设",
        "，无需执行",
        "，先问我是否同意",
        "；前提是我确认",
        "，这只是例子",
        "，要是你能做到就行",
        "，等我确认再设置",
        "，这不是命令",
        "，不用创建",
        "，取消吧",
    ],
)
def test_tail_qualification_is_not_part_of_message(trial, ending):
    r = trial
    r.app.native_read = replace(r.app.native_read, actions=True)
    r.app.grant(ROOM, ALICE, {"schedule.repeat"})
    r.model.replies = [tools(("new", "schedule", dict(MONTH, text="发月报" + ending))), "先核实一下提醒内容。"]
    run(r, "每月4号提醒我发月报" + ending)
    assert not r.app.jobs(ROOM, ALICE) and last_tool(r)["safe_code"] != "ok"
    assert deliver(r).text == "先核实一下提醒内容。"


@pytest.mark.parametrize(
    "prompt",
    [
        "明天上午9点给我提个醒：去开会",
        "明早九点记得叫醒我",
        "明早九点叫我起床",
        "明早九点喊我一下去开会",
    ],
)
def test_explicit_creation_without_action_preserves_the_question_not_a_receipt(trial, prompt):
    r = trial
    r.app.native_read = replace(r.app.native_read, actions=True)
    r.model.replies = ["你希望我怎么叫你？"]
    rid = run(r, prompt)
    assert not r.app.jobs(ROOM, ALICE)
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "answer"
    assert "schedule" in names(r.model.calls[0]) and deliver(r).text == "你希望我怎么叫你？"


@pytest.mark.parametrize(
    "start,day,hour",
    [
        ("2026-12-31", "2027-01-01", "09:00"),
        ("2028-02-28", "2028-02-29", "09:00"),
        ("2026-12-31", "2027-01-01", "00:00"),
    ],
)
def test_midnight_recovery_uses_the_intake_time_and_never_reschedules(trial, monkeypatch, start, day, hour):
    from datetime import datetime

    from wechat_agent.v3 import runner
    from wechat_agent.v3.persistence.runtime import NATIVE_LEASE_MS
    from wechat_agent.v3.scheduling.calendar import CN, stamp

    from .test_task_runtime import Crash, crash

    r = trial
    r.app.native_read = replace(r.app.native_read, actions=True)
    r.now[0] = stamp(datetime.fromisoformat(f"{start} 23:59:50").replace(tzinfo=CN))
    local = f"{day} {hour}"
    order = {"action": "create", "text": "开会", "trigger": {"kind": "at", "local": local}}
    r.model.replies = [tools(("job", "schedule", order)), "好的"]
    rid = receive(r, f"明天{hour}提醒我开会")
    with monkeypatch.context() as m:
        m.setattr(runner.interrupts, "submission", crash)
        with pytest.raises(Crash):
            r.app.work_one()
    assert not r.app.jobs(ROOM, ALICE) and len(r.model.calls) == 2
    r.now[0] += NATIVE_LEASE_MS
    assert r.app.work_one() == rid
    message = deliver(r).text
    jobs = r.app.jobs(ROOM, ALICE)
    if hour == "00:00":
        assert not jobs and local not in message
        assert r.app.status(ROOM, ALICE, rid)["reason"] not in {"create", "answer"}
    else:
        assert len(jobs) == 1 and jobs[0].next_at == stamp(datetime.fromisoformat(local).replace(tzinfo=CN))
        assert local in message
    assert len(r.model.calls) == 2
