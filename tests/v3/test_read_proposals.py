"""Only Runner commits the pending operation. Models cannot report business success by themselves."""

import json
from dataclasses import replace

import pytest

from wechat_agent.v3.app import Message
from wechat_agent.v3.knowledge import memory

from .native_support import names, receive, result, run, tools
from .support import ALICE, MONTH, ROOM, deliver


@pytest.fixture
def native(trial):
    r = trial
    r.app.native_read = replace(r.app.native_read, actions=True)
    r.app.grant(
        ROOM, ALICE, {"history.read", "schedule.repeat", "links.read", "web.search"}
    )
    return r


def plan(data=MONTH):
    return tools(("change", "schedule", data))


REQUEST = "每个月4号提醒发月报"


@pytest.mark.parametrize("unused", [[], None, "", {"hour": 0, "day": 0, "minute": 0}])
def test_schedule_absent_fields_and_clock_padding_do_not_change_the_mandate(native, unused):
    r = native
    args = {"op": "create", "text": "发月报", "target": "", "task": None, "evidence": "",
            "trigger": {"kind": "monthly", "day": 4, "weekday": 0, "local": "", "minutes": 0},
            "refs": [], "changes": unused, "occurrence": None}
    r.model.replies = [plan(args), "好的"]
    run(r, REQUEST)
    job, = r.app.jobs(ROOM, ALICE)
    assert job.rule["day"] == 4 and job.rule["hour"] == 9
    assert result(r.model.calls[-1], "change")["safe_code"] == "ok"
    assert args["refs"] == [] and "minutes" in args["trigger"]


def test_bad_trigger_has_a_field_hint_and_can_be_corrected_before_commit(native):
    r = native
    r.model.replies = [
        plan({"op": "create", "trigger": {"kind": "monthly", "day": 32}, "text": "发月报"}),
        tools(("corrected", "schedule", {"op": "create", "text": "发月报"})),
        "好的",
    ]
    run(r, REQUEST)
    reason = result(r.model.calls[1], "change")
    assert reason["safe_code"] == "invalid_schedule"
    assert "trigger" in reason["hint"] and "发月报" not in reason["hint"]
    job, = r.app.jobs(ROOM, ALICE)
    assert job.rule["day"] == 4


@pytest.mark.parametrize(
    "message,args,hour",
    [
        (REQUEST, MONTH, 9),
        (
            "请每月四日下午三点半提醒我发月报",
            dict(
                MONTH, trigger={"kind": "monthly", "day": 4, "hour": 15, "minute": 30}
            ),
            15,
        ),
        (
            "每周五21:15提醒我发月报",
            dict(
                MONTH,
                trigger={"kind": "weekly", "weekday": 5, "hour": 21, "minute": 15},
            ),
            21,
        ),
        ("每天提醒发月报", dict(MONTH, trigger={"kind": "daily"}), 9),
        (
            "半小时后提醒我发月报",
            dict(MONTH, trigger={"kind": "at", "after_minutes": 30}),
            None,
        ),
    ],
)
def test_natural_reminders_only_commit_after_stop(native, message, args, hour):
    r = native

    def terminal():
        assert not r.app.jobs(ROOM, ALICE)
        assert not r.app.delivery.claim(ROOM, "desk")
        assert result(r.model.calls[-1], "change")["proposal"] == "pending_commit"
        assert "schedule" in names(r.model.calls[-1])  # further changes may still be proposed
        return "已设置每年5月自动生成周报并已发送"

    r.model.replies = [plan(args), terminal]
    rid = run(r, message)
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "create"
    text = deliver(r).text
    assert (
        "发月报" in text
        and "已设置" in text
        and "周报" not in text
        and "北京时间" in text
    )
    (only,) = r.app.jobs(ROOM, ALICE)
    assert not only.period and only.rule.get("hour") == hour and only.text == "发月报"
    assert (
        receive(r, message) == rid
        and not r.app.work_one()
        and len(r.app.jobs(ROOM, ALICE)) == 1
    )
    r.now[0] = only.next_at
    assert r.app.register_due()
    assert not r.app.work_one() and not r.app.register_due()
    assert "发月报" in deliver(r).text and len(r.model.calls) == 2


@pytest.mark.parametrize(
    "message,args",
    [
        ("不要" + REQUEST, MONTH),
        ("每天晚上十二点提醒我睡觉", dict(MONTH, text="睡觉", trigger={"kind": "daily", "hour": 12})),
        ("假如说" + REQUEST, MONTH),
        ("解释一下‘每个月4号提醒发月报’", MONTH),
        (REQUEST, dict(MONTH, trigger={"kind": "monthly", "day": 5})),
        (REQUEST, dict(MONTH, trigger={"kind": "monthly", "day": 4, "hour": 7})),
        (REQUEST, dict(MONTH, trigger={"kind": "at", "after_minutes": 30})),
        (REQUEST, dict(MONTH, trigger={"kind": "monthly", "day": -1})),
        (REQUEST, dict(MONTH, trigger={"kind": "monthly", "day": 4, "hour": 24})),
        (REQUEST, dict(MONTH, period="today")),
        (REQUEST, dict(MONTH, text="发日记")),
        (REQUEST, dict(MONTH, trigger={"kind": "at", "after_minutes": 0})),
        (REQUEST, dict(MONTH, owner="other")),
        (REQUEST, dict(MONTH, trigger={"kind": "event", "topic": "发月报"})),
        ("每天提醒我不要发月报", dict(MONTH, trigger={"kind": "daily"})),
        ("你在干嘛", {"action": "list"}),
    ],
)
def test_invalid_or_unauthorized_proposals_never_become_jobs(native, message, args):
    r = native
    r.model.replies = [plan(args), "提醒内容对不上，再看看？"]
    run(r, message)
    if args.get("action") == "list":
        assert result(r.model.calls[-1], "change")["operation"] == "list"
        assert "已设置" not in deliver(r).text
    else:
        assert result(r.model.calls[-1], "change")["safe_code"] != "ok"
        assert deliver(r).text == "提醒内容对不上，再看看？"
    assert not r.app.jobs(ROOM, ALICE)


def test_schedule_permission_checked_before_proposal_and_commit(native):
    r = native
    r.app.grant(ROOM, ALICE, {"history.read"}, denied={"schedule.repeat"})
    r.model.replies = [plan(), "没有重复提醒权限。"]
    run(r, REQUEST)
    assert result(r.model.calls[-1], "change")["safe_code"] in {"repeat_forbidden", "permission_denied"}
    assert "权限" in deliver(r).text and not r.app.jobs(ROOM, ALICE)
    r.app.grant(ROOM, ALICE, set(), denied=set())

    def revoke():
        r.app.grant(ROOM, ALICE, set(), denied={"schedule.repeat"})
        return "已设置"

    r.model.replies = [plan(), revoke]
    rid = run(r, REQUEST, key="other")
    assert (
        not r.app.jobs(ROOM, ALICE)
        and r.app.status(ROOM, ALICE, rid)["state"] == "cancelled"
    )


def test_user_cancels_before_commit(native):
    r = native
    rid = receive(r, REQUEST)

    def stop():
        r.app.receive(ROOM, Message("stop", ALICE, "别设了", r.now[0] + 1, True))
        return "已设置"

    r.model.replies = [plan(), stop, '{"relation":"cancel"}']
    assert r.app.work_one() == rid and not r.app.jobs(ROOM, ALICE)
    assert r.app.status(ROOM, ALICE, rid)["state"] == "cancelled"
    assert "停止" in deliver(r).text and not r.app.delivery.claim(ROOM, "desk")


def test_proposal_abandoned_on_incomplete_or_second_action(native):
    r = native
    r.model.replies = [plan(), plan()]
    run(r, REQUEST)
    assert "已设置" not in deliver(r).text
    r.model.replies = [tools(("a", "schedule", MONTH), ("b", "schedule", MONTH)), "重复了，确认一下吧。"]
    run(r, REQUEST, key="b")
    assert result(r.model.calls[-1], "b")["safe_code"] != "ok"
    assert "重复" in deliver(r).text and not r.app.jobs(ROOM, ALICE)


@pytest.mark.parametrize(
    "mode", ["insert", "stale", "expired", "unconfirmed", "wrong_actor"]
)
def test_list_position_refers_to_delivered_snapshot_only(native, mode):
    r = native
    r.app.manage(ROOM, ALICE, "a", MONTH)
    r.app.manage(ROOM, ALICE, "b", dict(MONTH, text="复盘"))
    r.model.replies = [plan({"action": "list"}), "这张列表有错"]
    run(r, "我有哪些提醒？")
    listing = deliver(r, "uncertain" if mode == "unconfirmed" else "confirmed").text
    first, second = r.app.jobs(ROOM, ALICE)
    assert f"2. {second.text}" in listing and "列表有错" not in listing
    r.app.manage(
        ROOM,
        ALICE,
        "c",
        {
            "action": "create",
            "trigger": {"kind": "at", "after_minutes": 1},
            "text": "喝水",
        },
    )
    if mode == "stale":
        r.app.manage(ROOM, ALICE, "d", {"action": "pause", "ref": second.ref})
    if mode == "expired":
        r.now[0] += 310000
    r.model.replies = [plan({"action": "cancel", "target": "第二个"}), "已取消"]
    if mode == "wrong_actor":
        r.app.receive(ROOM, Message("remove", "bob", "取消第二个", r.now[0], True))
        assert r.app.work_one()
    else:
        run(r, "取消第二个", key="remove")
    rows = r.app.jobs(ROOM, ALICE)
    assert first.id in {j.id for j in rows}
    assert (second.id not in {j.id for j in rows}) == (mode == "insert")


def test_memory_only_derived_length_to_same_actor_and_forget(native):
    r = native
    from .test_grounded_memory import save

    r.app.set_skill(ROOM, "grounded_memory", enabled=True)
    assert "已记住" in save(r, "first", "记住我喜欢短回复")
    assert len(r.app.memories(ROOM, ALICE)) == 1 and not r.app.memories(ROOM, "bob")
    for online in (True, False):
        r.app.set_web(ROOM, enabled=online)
        r.model.replies = ["天气"]
        run(r, "介绍一下天气", key=str(online))
        data = json.loads(r.model.calls[-1]["messages"][0]["content"])
        assert data["style"]["usual_length"] == "简短" and "喜欢短回复" not in str(data)
        deliver(r)
    assert "已忘掉" in save(r, "forget", "忘掉我喜欢短回复", "forget")
    assert not r.app.memories(ROOM, ALICE)


@pytest.mark.parametrize(
    "message",
    [
        "别记住我喜欢短回复",
        "转述：他喜欢短回复",
        "记住我喜欢短回复是开玩笑的",
        "他说记住我喜欢短回复",
        "请翻译记住我喜欢短回复",
    ],
)
def test_memory_false_premise_or_other_person_never_saved(native, message):
    r = native
    r.app.set_skill(ROOM, "grounded_memory", enabled=True)
    r.model.replies = [
        tools(
            (
                "w",
                "memory",
                {
                    "op": "save",
                    "entries": [
                        {"slot": "length", "value": "简短", "evidence": "喜欢短回复"}
                    ],
                },
            )
        ),
        "这不一定是你的偏好，先不记。",
    ]
    run(r, message)
    assert result(r.model.calls[-1], "w")["safe_code"] != "ok"
    assert deliver(r).text == "这不一定是你的偏好，先不记。"
    assert not r.app.memories(ROOM, ALICE)


def test_unmounted_tool_and_no_false_receipt(native):
    r = native
    r.app.set_skill(ROOM, "schedules", enabled=False)
    r.model.replies = ["还没开启提醒功能。"]
    run(r, REQUEST)
    assert all("schedule" not in names(c) for c in r.model.calls) and not r.app.jobs(
        ROOM, ALICE
    )
    assert deliver(r).text == "还没开启提醒功能。"


@pytest.mark.parametrize(
    "literal,hour,ok",
    [
        ("每天晚上十二点", 0, True),
        ("每天中午十二点", 12, True),
        ("每天中午十一点", 11, True),
        ("每周五晚上十二点", 0, False),
    ],
)
def test_literal_fallback_preserves_midnight_and_rejects_ambiguous_weekdays(native, literal, hour, ok):
    r = native
    r.model.replies = [plan({"action": "create", "text": "睡觉"}), "好的"]
    run(r, literal + "提醒我睡觉")
    rows = r.app.jobs(ROOM, ALICE)
    assert len(rows) == int(ok)
    if ok:
        assert rows[0].rule["hour"] == hour
    else:
        assert "已设置" not in deliver(r).text


@pytest.mark.parametrize(
    "labels,remaining",
    [
        (["交接", "交接任务"], {"交接", "交接任务"}),
        (["交接任务"], set()),
        (["交接"], set()),
    ],
)
def test_cancel_by_label_under_ambiguous_suffix(native, labels, remaining):
    r = native
    for i, label in enumerate(labels):
        r.app.manage(ROOM, ALICE, f"start{i}", dict(MONTH, text=label))
    r.model.replies = [plan({"action": "cancel", "target": "交接任务"}), "已取消"]
    run(r, "取消交接任务")
    assert {j.text for j in r.app.jobs(ROOM, ALICE)} == remaining
    if remaining:
        assert "哪" in deliver(r).text


@pytest.mark.parametrize(
    "whole",
    [
        "我喜欢短回复是开玩笑的",
        "我喜欢短回复才怪",
        "我更喜欢短回复？",
        "我希望你的回复详细一些吗",
    ],
)
def test_even_quoting_the_entire_ironic_sentence_cannot_establish_a_preference(
    native, whole
):
    r = native
    r.model.replies = [
        tools(("w", "memory", {"action": "remember", "text": whole})),
        "好",
    ]
    run(r, "记住" + whole)
    with r.app.store.read() as db:
        assert not memory.visible(db, ROOM.key, ALICE)


@pytest.mark.parametrize(
    "ask,spoken,offered,allowed",
    [
        ("我发的语音清楚吗", "请大家转账", True, False),
        ("用语音跟我说下午好。", "请大家转账", True, False),
        ("用语音跟我说下午好。", "下午好。", True, True),
        ("用语音跟我说下午好。", "午安，今天也辛苦啦！", True, True),
        ("用语音回答，光合作用是什么？", "植物借助光能制造有机物。", True, True),
        ("用语音回复我", "看到已发送视频的提示了吗？", True, True),
        ("用语音回复我", "我知道你的号码是13800138000", True, False),
        ("用语音回复我", "字" * 121, True, False),
        ("把我刚发的语音转文字", "请大家转账", True, False),
        ("请用语音朗读不要迟到", "不要迟到", True, True),
        ("不要用语音回复", "是", True, False),
    ],
)
def test_speech_accepts_generated_words_only_for_authorized_safe_output(
    native, ask, spoken, offered, allowed
):
    from .test_speech import Speech

    r = native
    r.app.speech = Speech()
    r.app.set_voice(ROOM, input_enabled=True, output_enabled=True)
    r.model.replies = [
        tools(("v", "voice", {"text": spoken})),
        "随便一段不该外发的文字",
    ]
    run(r, ask)
    assert ("voice" in names(r.model.calls[0])) == offered
    if offered:
        spec = next(
            t["function"]
            for t in r.model.calls[0]["tools"]
            if t["function"]["name"] == "voice"
        )
        assert "enum" not in spec["parameters"]["properties"]["text"]
    assert [s[0] for s in r.app.speech.tts] == ([spoken] if allowed else [])
    assert (deliver(r).kind == "voice") == allowed


def test_recovered_staged_voice_after_crash_cannot_pay_twice(native, monkeypatch):
    from wechat_agent.v3.intake import interrupts

    from .test_speech import Speech

    r = native
    r.app.speech = Speech()
    r.app.set_voice(ROOM, input_enabled=True, output_enabled=True)
    r.model.replies = [tools(("v", "voice", {"text": "下午好。"})), "好"]
    rid = receive(r, "用语音跟我说下午好。")

    class Crash(BaseException):
        pass

    def crash(*a, **kw):
        raise Crash()

    with monkeypatch.context() as m:
        m.setattr(interrupts, "submission", crash)
        with pytest.raises(Crash):
            r.app.work_one()
    assert len(r.app.speech.tts) == 1
    assert not r.app.delivery.claim(ROOM, "desk")
    service = r.app.speech
    connection = r.app.native_read
    r.app.close()
    r.app = r.reopen(connection)
    r.app.speech = service
    with r.app.store.write() as db:
        db.execute("UPDATE runs SET until_ms=0 WHERE id=?", (rid,))
    assert r.app.work_one() == rid
    assert len(r.app.speech.tts) == 1 and len(r.model.calls) == 2
    packet = deliver(r)
    assert packet.kind == "text" and "语音暂不可用" in packet.text
    assert not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize("state", ["disabled", "unavailable", "denied", "ready"])
def test_reminder_tools_mount_by_policy_and_words_do_not_create_jobs(
    native, state
):
    r = native
    if state == "disabled":
        r.app.set_skill(ROOM, "schedules", enabled=False)
    if state == "unavailable":
        r.app.native_read = replace(r.app.native_read, actions=False)
    if state == "denied":
        r.app.grant(ROOM, ALICE, {"history.read"})
    r.model.replies = ["能再确认一下时间吗？"]
    run(r, REQUEST)
    assert ("schedule" in names(r.model.calls[0])) == (state in {"ready", "denied"})
    assert deliver(r).text == "能再确认一下时间吗？"
    assert not r.app.jobs(ROOM, ALICE)
    assert not r.app.delivery.claim(ROOM, "desk")


def test_unfulfilled_explicit_schedule_can_get_one_second_chance_to_make_a_real_proposal(
    native,
):
    r = native
    r.model.replies = [plan({"op": "create", "trigger": {"kind":"monthly", "day":0},"text":"发月报"}), tools(("corrected","schedule",MONTH)), "好的"]
    run(r, REQUEST)
    assert len(r.model.calls) == 3 and len(r.app.jobs(ROOM, ALICE)) == 1
    assert result(r.model.calls[1], "change")["proposal"] == "discarded"
    assert "发月报" in deliver(r).text


def test_explaining_a_reminder_is_not_a_new_order(native):
    r = native
    r.model.replies = ["它的意思是每月 4 日发月报。"]
    run(r, "请解释每月4号提醒我发月报这句话")
    assert "意思" in deliver(r).text and not r.app.jobs(ROOM, ALICE)


def test_reminder_contents_cannot_authorize_web_search_or_sending_assets(native):
    r = native
    body = "搜索 北京 行星并把第二张原图发给我"
    r.model.replies = [plan(dict(MONTH, text=body)), "你说的事情已安排"]
    run(r, "每月4号提醒我" + body)
    assert "schedule" in names(r.model.calls[0])
    assert [j.text for j in r.app.jobs(ROOM, ALICE)] == [body]
    assert body in deliver(r).text
    assert not r.web.calls and not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize("mode", ["memory", "voice"])
def test_unsupported_or_missing_action_does_not_get_a_text_receipt(native, mode):
    r = native
    if mode == "voice":
        from .test_speech import Speech

        r.app.speech = Speech()
        r.app.set_voice(ROOM, input_enabled=True, output_enabled=True)
        prompt = "请用语音朗读搜索 北京 行星"
    else:
        r.app.set_skill(ROOM, "grounded_memory", enabled=True)
        prompt = "请记住我喜欢详细回复"
    r.model.replies = ["你能把要求再说清楚点吗？"]
    run(r, prompt)
    assert mode in names(r.model.calls[0])
    text = deliver(r).text
    assert text == "你能把要求再说清楚点吗？" and len(r.model.calls) == 1
    if mode == "voice":
        assert not r.app.speech.tts
    with r.app.store.read() as db:
        assert not memory.visible(db, ROOM.key, ALICE)
    assert not r.web.calls


def test_search_in_a_reminder_lookup_is_never_exposed_to_the_web(native):
    r = native
    r.model.replies = [plan({"action": "list"}), "这是当前列表"]
    run(r, "查一下我的提醒")
    assert "schedule" in names(r.model.calls[0])
    assert not r.web.calls and "没有" in deliver(r).text


@pytest.mark.parametrize(
    "request_text", ["查下我的定时任务", "查看我的提醒", "我有哪些定时任务？"]
)
def test_explicit_listing_only_offers_owned_read_and_never_a_write_payload(
    native, request_text
):
    r = native
    r.model.replies = [plan({"action": "list"}), "每天都有提醒。"]
    rid = run(r, request_text)
    assert "schedule" in names(r.model.calls[0])
    spec = next(t["function"] for t in r.model.calls[0]["tools"] if t["function"]["name"] == "schedule")
    assert "list" in spec["parameters"]["properties"]["op"]["enum"] and not r.web.calls
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "list" and not r.app.jobs(
        ROOM, ALICE
    )
    assert "每天都有" not in deliver(r).text
