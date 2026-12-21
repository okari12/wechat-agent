from datetime import datetime

import pytest

from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.plugins import schedules
from wechat_agent.v3.scheduling import reminder_time
from wechat_agent.v3.scheduling.calendar import CN, stamp

from .native_support import run
from .support import ALICE, ROOM, deliver

ANCHOR = stamp(datetime(2026, 12, 20, 23, 58, tzinfo=CN))


@pytest.mark.parametrize(
    "order",
    [
        "明早九点提醒我开会",
        "提醒我明早九点开会",
        "提醒我明天上午九点，开会",
        "提醒我2026-12-21 09:00 开会",
        "明天上午9点喊我开会",
        "明天09:00叫我开会",
        "2026-12-21 09:00提醒我开会",
    ],
)
def test_local_order(order):
    assert schedules.create({"anchor": ANCHOR}, order, {"text": "开会"}) == {
        "action": "create", "text": "开会", "trigger": {"kind": "at", "local": "2026-12-21 09:00"}}


@pytest.mark.parametrize(
    "order",
    [
        "以后叫我小周",
        "明早九点叫我小周",
        "每天叫我小周",
        "别设置提醒",
        "明天不要提醒我开会",
        "他说明早九点提醒我开会",
        "翻译一下‘明早九点提醒我开会’",
        "每周五发群报",
        "明早九点提醒我开会吗？",
        "查看我的提醒",
        "明早九点提醒我开会是什么意思",
    ],
)
def test_no_order(trial, order):
    trial.model.replies = ["只是讨论。"]
    run(trial, order)
    assert not trial.app.jobs(ROOM, ALICE)
    assert "已设置" not in deliver(trial).text


@pytest.mark.parametrize(
    "order,missing",
    [
        ("明天提醒我开会", "time"),
        ("明早九点提醒我", "text"),
        ("提醒我开会", "time"),
        ("今早九点提醒我开会", "time_passed"),
        ("明天25:00提醒我开会", "time"),
        ("明晚十二点提醒我开会", "time"),
        ("明早9:60提醒我开会", "time"),
        ("2027-02-29 09:00提醒我开会", "time"),
    ],
)
def test_missing(order, missing):
    with pytest.raises(Rejected) as err:
        schedules.create({"anchor": ANCHOR}, order, {"text": "开会"} if "开会" in order else {})
    assert str(err.value) in {"time": {"invalid_schedule", "reminder_missing_time"},
                              "text": {"reminder_missing_text"}, "time_passed": {"time_passed"}}[missing]


def test_condition():
    with pytest.raises(Rejected, match="reminder_conditional"):
        schedules.create({"anchor": ANCHOR}, "如果有票，明早九点提醒我买票", {"text": "买票"})


@pytest.mark.parametrize(
    "trigger",
    [
        {"local": "2026-12-22 09:00"},
        {"local": "2026-12-21 09:00", "after_minutes": 542},
        {"after_minutes": 542},
    ],
)
def test_validate_uses_original_anchor(trigger):
    args = {"action": "create", "trigger": {"kind": "at", **trigger}, "text": "开会"}
    with pytest.raises(Rejected, match="invalid_schedule"):
        reminder_time.verify("明早九点提醒我开会", args["trigger"], ANCHOR)


@pytest.mark.parametrize(
    "when,subject",
    [
        ("每个月 4 号", "发月报"),
        ("每月最后一天", "核对账单"),
        ("每月底", "核对账单"),
        ("每周五晚上九点", "看看设备"),
        ("每天", "练琴"),
        ("明早九点", "一起开会"),
        ("明早九点二十五分", "看医生"),
        ("明天九点钟", "开会"),
        ("后天上午九点半", "看医生"),
        ("每天 9:15", "准备 Project A 资料"),
        ("半小时后", "拿快递"),
        ("三十分钟后", "收衣服"),
        ("每隔两小时", "喝水"),
    ],
)
def test_word_order_cannot_change_date_cadence_or_original_subject(when, subject):
    original = schedules.create({"anchor": ANCHOR}, f"{when}提醒我{subject}", {"text": subject})
    assert original and original["text"] == subject
    assert schedules.create({"anchor": ANCHOR}, f"提醒我{when}{subject}", {"text": subject}) == original


def test_recurring_span_including_prefix_uses_the_same_time_parser():
    when = "以后每月四号"
    trigger = reminder_time.parse(when, ANCHOR)
    assert trigger == {"kind": "monthly", "day": 4}
    assert schedules.create({"anchor": ANCHOR}, f"提醒我{when}发月报", {"text": "发月报"})["trigger"] == trigger
    with pytest.raises(Rejected):
        reminder_time.parse("以后有空每月四号", ANCHOR)


@pytest.mark.parametrize(
    "text",
    [
        "提醒我明天25:01开会",
        "提醒我明早九点开会吗？",
        "提醒我明天九点开会，算了",
        "提醒我每周一或周二开会",
        "提醒我每个月4号晚上发月报",
        "提醒我每月4号晚上25点发月报",
        "提醒我每天七点一刻吃早饭",
        "提醒我每天九点三楼开会",
        "提醒我每天九点和下午两点喝水",
        "提醒我每月4号发月报，先别设置",
        "如果顺利，提醒我每个月4号发月报",
        "他说明天提醒我每个月4号发月报",
        "请翻译提醒我每个月4号发月报",
        "不要提醒我每个月4号发月报",
        "以后叫我小明",
    ],
)
def test_verb_first_does_not_expand_ambiguous_or_withheld_authority(text):
    with pytest.raises(Rejected):
        schedules.create({"anchor": ANCHOR}, text, {"text": next((s for s in ("发月报", "开会", "吃早饭", "喝水", "小明") if s in text), "")})
