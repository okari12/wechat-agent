"""Group permission, reservation and classifier failures never turn into automatic commands."""
import json

import pytest

from wechat_agent.v3.contracts import Message, Rejected
from .support import ALICE, ROOM, ask, deliver
from .test_media import OTHER, offer, photos, picture, put

REPLY = {"action": "reply", "reason": "question"}
SKIP = {"action": "skip", "reason": "unrelated"}
STICKER = {"action": "sticker_only", "reason": "echo", "label": "赞"}


def post(rig, key, text, *, actor=ALICE, delay=0, direct=False, reply="", scope=ROOM):
    rig.now[0] += delay
    return rig.app.receive(scope, Message(key, actor, text, rig.now[0], direct, reply_to=reply))


def test_default_quiet_and_no_inference_for_people_talking_to_one_another(rig):
    rig.app.configure(OTHER, enabled=True)
    assert not post(rig, "disabled", "谁能帮我看看这个问题")
    rig.app.set_participation(ROOM, free=True)
    assert not post(rig, "talk", "@小明 明天开会吗")
    assert not post(rig, "quote", "你怎么看", reply="somebody")
    assert not post(rig, "own", "你好", actor=ROOM.account)
    assert not post(rig, "web", "https://example.org/")
    assert not post(rig, "other", "需要帮忙", scope=OTHER)
    rig.app.backfill(ROOM, [Message("history", "bob", "你可以回答吗", rig.now[0])])
    assert rig.app.work_one() is None and not rig.model.calls


def test_skipping_releases_quota_and_explicit_always_bypasses_planner(rig):
    rig.app.set_participation(ROOM, free=True, cooldown_s=70, max_daily=1)
    first = post(rig, "one", "晚上好")
    assert not post(rig, "burst", "大家好", actor="bob")
    rig.model.replies = [SKIP]
    assert first and rig.app.work_one() == first
    assert rig.app.status(ROOM, ALICE, first)["state"] == "silent"
    assert not rig.app.delivery.claim(ROOM, "desk")
    assert rig.app.participation(ROOM)["used"] == 0
    second = post(rig, "two", "谁可以解释一下？", delay=10_000)
    rig.model.replies = [REPLY, {"text": "我来试试。"}]
    assert second and rig.app.work_one() == second
    assert deliver(rig).text == "我来试试。"
    assert not post(rig, "cool", "下一个呢？", delay=15_000)
    rig.app = rig.reopen()
    assert not post(rig, "capped", "这个呢？", delay=90_000)
    assert rig.app.participation(ROOM)["used"] == 1
    before = len(rig.model.calls)
    ask(rig, "help", "有什么功能", {"action": "help"})
    assert "记住" in deliver(rig).text and len(rig.model.calls) == before+1
    assert post(rig, "tomorrow", "有什么建议吗", delay=24*3_600_000)


@pytest.mark.parametrize("plan", [None, {"action": "create"}, {"action": "reply", "reason": "secret"},
                                  {"action": "skip", "reason": "unrelated", "text": "not allowed"}, STICKER])
def test_classifier_invalid_or_timeout_stays_silent_but_reason_is_visible(rig, plan):
    rig.app.set_participation(ROOM, free=True)
    def fail():
        raise TimeoutError("private")
    rig.model.replies = [plan or fail]
    run = post(rig, "try", "一个问题")
    assert run and rig.app.work_one() == run
    status = rig.app.status(ROOM, ALICE, run)
    assert status["state"] == "failed" and "private" not in str(status)
    assert not rig.app.delivery.claim(ROOM, "desk") and not rig.app.jobs(ROOM, ALICE)
    assert rig.app.participation(ROOM)["used"] == 0


def test_revoke_after_inference_or_lease_prevents_any_old_proactive_send(rig):
    rig.app.set_participation(ROOM, free=True)
    rig.model.replies = [REPLY, {"text": "第一句"}]
    run = post(rig, "one", "谁知道？")
    assert rig.app.work_one() == run
    packet = rig.app.delivery.claim(ROOM, "desk")
    assert packet
    rig.app.set_participation(ROOM)
    assert not rig.app.delivery.begin(ROOM, "desk", packet.attempt)
    rig.app.set_participation(ROOM, free=True)
    def revoke():
        rig.app.set_participation(ROOM)
        return REPLY
    rig.model.replies = [revoke]
    next_run = post(rig, "two", "继续", delay=200_000)
    assert next_run and rig.app.work_one() == next_run
    assert rig.app.status(ROOM, ALICE, next_run)["state"] == "cancelled"
    assert not rig.app.delivery.claim(ROOM, "desk")


def test_optional_echo_uses_approved_sticker_no_write_or_scope_injection(photos):
    rig = photos
    put(rig, offer(rig, "image"), picture())
    rig.app.save_sticker(ROOM, "赞", "image")
    rig.app.set_participation(ROOM, echo=True)
    assert not post(rig, "a", "太好了")
    assert not post(rig, "b", "太好了", actor="bob")
    rig.model.replies = [STICKER]
    run = post(rig, "c", "太好了", actor="carol")
    assert run and rig.app.work_one() == run
    assert deliver(rig).kind == "image"
    data = json.loads(rig.model.calls[0]["messages"][0]["content"])
    assert data["mode"] == "echo" and data["stickers"] == ["赞"] and "jobs" not in data


def test_bubble_only_after_real_silence_and_no_personal_preferences_in_reply(rig):
    ask(rig, "remember", "记住我爱吃饭", {"action": "remember", "text": "我爱吃饭"})
    deliver(rig)
    rig.app.set_participation(ROOM, bubble=True, quiet_s=600)
    assert not post(rig, "quiet", "开始聊天")
    assert not post(rig, "still", "不够安静", delay=599_999)
    rig.model.replies = [{"action": "reply", "reason": "bubble"}, {"text": "大家好！"}]
    run = post(rig, "wake", "群里好安静", delay=600_000)
    assert run and rig.app.work_one() == run
    assert deliver(rig).text == "大家好！"
    assert "我爱吃饭" not in str(rig.model.calls[-2:])


def test_cannot_disable_ordinary_direct_requests_or_interject_during_enabled_explicit_work(rig):
    rig.app.set_participation(ROOM, free=True)
    run = post(rig, "direct", "你好", direct=True)
    assert run and not post(rig, "random", "这个问题怎么样？", actor="bob")
    with pytest.raises(Rejected):
        rig.app.set_participation(ROOM, free=True, max_daily=0)
