"""E21. A pending choice is not authorization until its question has been delivered and answered."""

import pytest

from wechat_agent.v3.app import Message
from wechat_agent.v3.scheduling.receipts import TTL_MS

from .native_support import names, readonly_followup, receive, run
from .support import ALICE, MONTH, ROOM, deliver
from .test_read_proposals import native as native  # noqa: PLC0414
from .test_read_proposals import plan

REQUEST = "帮我取消发月报那个提醒。"
REPLY = "下午那条，早上的留着"


def say(r, text=REPLY, actor=ALICE, key="reply", **kw):
    return r.app.receive(ROOM, Message(key, actor, text, r.now[0], **kw))


def cancel(label):
    return plan({"action": "cancel", "target": label})


def job(r, hour, title="发月报", actor=ALICE):
    r.app.manage(
        ROOM, actor, f"{title}-{hour}", dict(MONTH, text=title, trigger=dict(MONTH["trigger"], hour=hour))
    )


def question(r):
    before = len(r.app.jobs(ROOM, ALICE))
    job(r, 9)
    job(r, 15)
    job(r, 11, "私下复盘")
    r.model.replies = [cancel("发月报"), "已经成功取消了，千万不要再问了"]
    rid = run(r, REQUEST)
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "clarify"
    assert len(r.app.jobs(ROOM, ALICE)) == before + 3
    assert "schedule" in names(r.model.calls[-2]) and len(r.app.jobs(ROOM, ALICE)) == before + 3
    assert "私下复盘" not in str(r.model.calls)
    return rid


@pytest.mark.parametrize(
    "reply,target,retained",
    [
        (REPLY, "下午", 9),
        ("下午那条", "下午那条", 9),
        ("取消早上那条", "早上", 15),
        ("第一个", "第一", 15),
        ("15:00那条", "15:00", 9),
        ("上午那个，下午的别删", "上午", 15),
    ],
)
@pytest.mark.parametrize("interrupted", [False, True])
def test_confirmed_question_allows_one_matching_owner_reply_after_restart(
    native, reply, target, retained, interrupted
):
    r = native
    question(r)
    packet = deliver(r)
    text = packet.text
    assert "09:00" in text and "15:00" in text and "私下复盘" not in text and text.endswith("？")
    if interrupted:
        assert say(r, "早上的", "bob", "b") is None
    profile = r.app.native_read
    r.app.close()
    r.app = r.reopen(profile)
    kwargs = {"reply_to": packet.item} if interrupted else {}
    rid = say(r, reply, **kwargs)
    assert rid and say(r, reply, **kwargs) == rid
    assert say(r, reply, key="repeat") is None
    r.model.replies = [cancel(target), "我把它全删了"]
    assert r.app.work_one() == rid
    assert "schedule" in names(r.model.calls[-2]) and "私下复盘" not in str(r.model.calls[-2])
    remaining = r.app.jobs(ROOM, ALICE)
    assert len(remaining) == 2
    assert [j.rule["hour"] for j in remaining if j.text == "发月报"] == [retained]
    assert "已取消" in deliver(r).text and not r.app.delivery.claim(ROOM, "desk")
    readonly_followup(r, say(r, "下午那条", key="another"))
    assert r.app.jobs(ROOM, ALICE) == remaining


@pytest.mark.parametrize(
    "state", ["pending", "uncertain", "revoked", "other", "superseded", "changed_subject"]
)
def test_question_that_never_reached_the_owner_or_is_superseded_cannot_authorize_changes(native, state):
    r = native
    question(r)
    if state != "pending":
        deliver(r, "uncertain" if state == "uncertain" else "confirmed")
    if state == "revoked":
        r.app.set_skill(ROOM, "schedules", enabled=False)
    if state == "other":
        assert say(r, actor="bob") is None
    elif state == "changed_subject":
        readonly_followup(r, say(r, "算了，已经没事了", key="stop"))
        readonly_followup(r, say(r))
    elif state == "superseded":
        readonly_followup(r, say(r, "这个问题改天再说", key="later"))
        readonly_followup(r, say(r))
    else:
        assert say(r) is None
    assert len(r.app.jobs(ROOM, ALICE)) == 3 and not r.app.work_one()


@pytest.mark.parametrize(
    "mode", ["revised", "inserted", "expired", "ambiguous", "retained", "wrong_choice", "changed_during_turn"]
)
def test_recheck_entire_choice_set_and_lease_before_cancelling(native, mode):
    r = native
    question(r)
    deliver(r)

    def alter():
        match = next(j for j in r.app.jobs(ROOM, ALICE) if j.text == "发月报" and j.rule["hour"] == 9)
        r.app.manage(ROOM, ALICE, "pause", {"action": "pause", "ref": match.ref})
        return "已取消"

    if mode == "expired":
        r.now[0] += TTL_MS
    if mode == "revised":
        alter()
    if mode == "inserted":
        job(r, 16)
    reply = {"retained": "下午那条，下午的留着", "ambiguous": "晚上那条"}.get(mode, REPLY)
    rid = say(r, reply)
    assert rid
    token = {"wrong_choice": "早上", "ambiguous": "晚上"}.get(mode, "下午")
    r.model.replies = [cancel(token), alter if mode == "changed_during_turn" else "提醒可能变了，再核对一下吧。"]
    assert r.app.work_one() == rid
    assert len(r.app.jobs(ROOM, ALICE)) == (4 if mode == "inserted" else 3)
    assert "已取消" not in deliver(r).text
    assert not r.app.delivery.claim(ROOM, "desk")


def test_no_binding_for_a_direct_account_or_unrelated_request(native):
    r = native
    assert not say(r)
    assert not receive(r, "", key="empty")


@pytest.mark.parametrize("latest", ["confirmed", "uncertain", "reset"])
def test_latest_question_always_supersedes_positions_in_earlier_list(native, latest):
    r = native
    job(r, 6, "交付")
    job(r, 7, "复盘")
    r.model.replies = [plan({"action": "list"}), "列表"]
    run(r, "我有哪些提醒？", key="list")
    old = deliver(r).text
    assert "2. 复盘" in old or "2. 交付" in old
    question(r)
    deliver(r, "uncertain" if latest == "uncertain" else "confirmed")
    if latest == "reset":
        readonly_followup(r, say(r, "没事了", key="stop"))
    r.model.replies = [cancel("第二项"), "已取消"]
    run(r, "取消第二项", key="go")
    saved = {(j.text, j.rule["hour"]) for j in r.app.jobs(ROOM, ALICE)}
    assert {("复盘", 7), ("交付", 6), ("发月报", 9)} <= saved
    assert (("发月报", 15) in saved) == (latest != "confirmed")


@pytest.mark.parametrize("text", ["下午", "15:00", "早上", "第二", "第一个", "第二项", "早上那条", REPLY])
def test_bare_response_in_a_different_conversation_does_not_cancel(native, text):
    r = native
    question(r)
    deliver(r)
    assert say(r, "两家餐厅选哪个？明天上午还是下午？", "bob", "b") is None
    assert not say(r, text) and not r.app.work_one()
    assert len(r.app.jobs(ROOM, ALICE)) == 3


def test_room_has_moved_on_can_still_explicitly_name_the_cancellation(native):
    r = native
    question(r)
    deliver(r)
    assert say(r, "两家餐厅选哪个？", "bob", "b") is None
    assert say(r, "第一个", key="restaurant") is None
    rid = say(r, "请取消下午那条提醒")
    r.model.replies = [cancel("下午"), "取消"]
    assert rid and r.app.work_one() == rid
    assert "15:00" in deliver(r).text and len(r.app.jobs(ROOM, ALICE)) == 2


@pytest.mark.parametrize("phase", ["queued", "staged"])
def test_retract_a_cancellation_until_the_actual_commit(native, phase):
    r = native
    question(r)
    deliver(r)
    reply = say(r)
    assert reply

    def withdraw():
        r.now[0] += 350
        key = say(r, "等一下，两条都别删了", key="hold")
        assert key and say(r, "等一下，两条都别删了", key="hold") == key
        return "已经删除"

    if phase == "queued":
        withdraw()
    else:
        r.model.replies = [cancel("下午"), withdraw]
        assert r.app.work_one() == reply
    assert not r.app.work_one()
    assert "没有取消" in deliver(r).text and not r.app.delivery.claim(ROOM, "desk")
    assert r.app.status(ROOM, ALICE, reply)["state"] == "cancelled"
    assert len(r.app.jobs(ROOM, ALICE)) == 3


def test_quote_only_the_delivered_question_when_chat_has_moved_on(native):
    r = native
    question(r)
    packet = deliver(r)
    assert say(r, "下午开会？", "bob", "other") is None
    rid = say(r, "下午", reply_to=packet.item)
    assert rid
    r.model.replies = [cancel("下午"), "取消"]
    assert r.app.work_one() == rid
    assert "15:00" in deliver(r).text and len(r.app.jobs(ROOM, ALICE)) == 2
