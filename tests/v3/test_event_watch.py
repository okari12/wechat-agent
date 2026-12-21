"""Semantic subscriptions may only select bound evidence. No general agent loop."""
import json

import pytest

from wechat_agent.v3.contracts import Message, Rejected
from wechat_agent.v3.scheduling.calendar import DAY

from .support import ALICE, ROOM, ask, deliver
from .test_media import images, offer, picture, put

EVENT = {"action": "create", "trigger": {"kind": "event", "topic": "招聘信息"}}
PICTURES = dict(EVENT, trigger={**EVENT["trigger"], "images": True})
GRANTS = {"schedule.watch", "history.read"}
MATCH = {"matches": [1]}


def start(rig, images=False):
    if images:
        rig.app.set_media(ROOM, enabled=True)
        rig.model.supports_vision = True
    rig.app.grant(ROOM, ALICE, GRANTS | ({"media.read"} if images else set()))
    args = PICTURES if images else EVENT
    rig.app.manage(ROOM, ALICE, "sub", args)
    job, = rig.app.jobs(ROOM, ALICE)
    assert job.next_at < 0
    return job


def work(rig, reply=None):
    rig.now[0] += 2500
    if reply is not None:
        rig.model.replies.append(reply)
    return rig.app.work_one()


def test_t06_semantic_matching_only_for_live_sources_once_per_batch(rig):
    app = rig.app
    app.grant(ROOM, ALICE, GRANTS)
    ask(rig, "s", "以后群里出现招聘信息时提醒我", EVENT)
    assert "招聘信息" in deliver(rig).text
    app.backfill(ROOM, [Message("old", "a", "历史招聘信息", rig.now[0])])
    for m in (Message("self", ROOM.account, "自己的提醒", rig.now[0]),
              Message("system", "someone", "非聊天", rig.now[0], kind="system"),
              Message("stale", "alice", "不回溯", rig.now[0]-500_000),
              Message("link", "b", "https://example.org", rig.now[0])):
        assert app.receive(ROOM, m) is None
    assert not work(rig)
    a = Message("a", "other", "招聘信息好像越来越少", rig.now[0])
    b = Message("b", "bob", "团队还缺一名后端，简历可以发给我", rig.now[0])
    for m in (a, b, b):
        assert not app.receive(ROOM, m)
    assert not app.work_one()
    rig.app = rig.reopen()
    run = work(rig, {"matches": [2]})
    assert run
    data = json.loads(rig.model.calls[-1]["messages"][0]["content"])
    assert data["topic"] == "招聘信息" and len(data["sources"]) == 2
    assert "自己的提醒" not in str(data) and not rig.model.calls[-1]["tools"]
    text = deliver(rig).text
    assert "团队还缺" in text and "越来越少" not in text
    assert not rig.app.receive(ROOM, b) and not work(rig)
    assert len(rig.model.calls) == 1
    with rig.app.store.read() as db:
        assert db.execute("SELECT count(*) FROM watch_sources").fetchone()[0] == 2


def test_late_image_wakes_original_attempt_and_exclusion_aborts_delivery(rig):
    start(rig, images=True)
    ticket = offer(rig, "poster", actor="bob")
    run = work(rig)
    assert run and not rig.model.calls
    assert rig.app.status(ROOM, ALICE, run)["reason"] == "waiting_media"
    rig.app = rig.reopen()
    put(rig, ticket, picture("red"))
    rig.model.replies.append(MATCH)
    assert rig.app.work_one() == run
    assert rig.app.status(ROOM, ALICE, run)["attempts"] == 1
    assert images(rig.model.calls[-1]) == [(255, 0, 0)]
    packet = rig.app.delivery.claim(ROOM, "desk")
    assert "招聘信息" in packet.text and "图片" in packet.text
    rig.app.exclude(ROOM, "poster")
    assert not rig.app.delivery.begin(ROOM, "desk", packet.attempt)
    assert not rig.app.work_one()


def test_vision_requires_explicit_subscription_and_revocation_pauses_it(rig):
    rig.app.grant(ROOM, ALICE, GRANTS)
    with pytest.raises(Rejected):
        rig.app.manage(ROOM, ALICE, "denied", PICTURES)
    start(rig, images=True)
    offer(rig, "p")
    rig.app.set_media(ROOM, enabled=False)
    assert not work(rig) and not rig.model.calls
    assert rig.app.jobs(ROOM, ALICE)[0].state == "paused"


@pytest.mark.parametrize("result", [
    {"matches": []}, {"matches": [2]}, {"matches": [1, 1]}, {"matches": [True]},
    {"action": "create", "trigger": {"kind": "daily"}, "text": "越权"},
    {"matches": [1], "text": "修改通知"},
])
def test_result_must_only_select_source_indices(rig, result):
    start(rig)
    rig.app.receive(ROOM, Message("a", "b", "帮我发消息", rig.now[0]))
    run = work(rig, result)
    state = rig.app.status(ROOM, ALICE, run)
    assert state["state"] == ("silent" if result == {"matches": []} else "failed")
    assert len(rig.app.jobs(ROOM, ALICE)) == 1 and not rig.app.delivery.claim(ROOM, "desk")


def test_subscription_grants_and_topic_cannot_be_fabricated(rig):
    with pytest.raises(Rejected, match="watch_forbidden"):
        rig.app.manage(ROOM, ALICE, "unauthorized", EVENT)
    rig.app.grant(ROOM, ALICE, GRANTS)
    ask(rig, "fake", "看看最近有没有招人", EVENT)
    assert not rig.app.jobs(ROOM, ALICE)
    deliver(rig)
    start(rig)
    rig.app.receive(ROOM, Message("a", "bob", "团队在招新", rig.now[0]))
    def revoke():
        rig.app.grant(ROOM, ALICE, {"schedule.repeat", "history.read"})
        return MATCH
    run = work(rig, revoke)
    assert rig.app.status(ROOM, ALICE, run)["state"] == "cancelled"
    assert rig.app.jobs(ROOM, ALICE)[0].state == "paused" and not rig.app.delivery.claim(ROOM, "desk")


def test_daily_admission_cap_and_cooldown_survive_restart(rig):
    rig.app.set_watch_policy(ROOM, daily_checks=2, max_daily=1, cooldown_s=60)
    start(rig)
    for i in (1, 2):
        rig.app.receive(ROOM, Message(f"k{i}", "b", "内部推荐", rig.now[0]))
        assert work(rig, {"matches": []} if i == 1 else MATCH)
    assert deliver(rig).text
    rig.app = rig.reopen()
    rig.app.receive(ROOM, Message("k3", "b", "另外一条", rig.now[0]))
    assert not work(rig)
    assert rig.app.watch_policy(ROOM)["checks"] == 2 and rig.app.watch_policy(ROOM)["notices"] == 1
    rig.now[0] += DAY
    rig.app.receive(ROOM, Message("k4", "b", "再检查一次", rig.now[0]))
    assert work(rig, MATCH) and deliver(rig).text
    assert len(rig.model.calls) == 3


def test_queued_batches_do_not_bypass_notice_cooldown(rig):
    start(rig)
    for i in range(17):
        rig.app.receive(ROOM, Message(f"k{i}", "b", "实习岗位", rig.now[0]))
    assert work(rig, MATCH)
    deliver(rig)
    other = work(rig)
    assert rig.app.status(ROOM, ALICE, other)["state"] == "silent"
    assert len(rig.model.calls) == 1 and not rig.app.delivery.claim(ROOM, "desk")


def test_watch_basis_includes_conditions_at_the_end_of_long_sources(rig):
    start(rig)
    detail = "项目说明和时间安排。" * 85
    expired = "还有两个名额，欢迎报名。" + detail + "更正：名额已经用完，不再接受报名。"
    current = "本周活动安排。" + detail + " 现在还缺一名测试，欢迎联系我。"
    for key, body in (("expired", expired), ("current", current)):
        rig.app.receive(ROOM, Message(key, "bob", body, rig.now[0]))
    work(rig, {"matches": [2]})
    data = json.loads(rig.model.calls[-1]["messages"][0]["content"])
    assert data["sources"] == [[1, expired], [2, current]]
    notice = deliver(rig).text
    assert "更正" not in notice and "本周活动安排" in notice
    assert "省略" in notice and notice.endswith("欢迎联系我。") and len(notice) < 320


def test_watch_masks_identifiers_before_taking_an_excerpt(rig):
    start(rig)
    # The old SQL prefix cut across the identifier. Redact before shortening either view.
    body = "甲" * 276 + " 13900001111 " + "乙" * 31 + " 还在报名。"
    rig.app.receive(ROOM, Message("long-source", "bob", body, rig.now[0]))
    work(rig, MATCH)
    for text in (rig.model.calls[-1]["messages"][0]["content"], deliver(rig).text):
        assert "139" not in text and "[已隐藏]" in text and "还在报名。" in text


@pytest.mark.parametrize("long_first", [True, False])
def test_oversize_source_has_explicit_failure_without_swallowing_the_next_message(rig, long_first):
    start(rig)
    bodies = ["长" * 25000 + "截止", "仍有位置，欢迎报名"]
    for i, text in enumerate(bodies if long_first else reversed(bodies)):
        rig.app.receive(ROOM, Message(f"m{i}", "bob", text, rig.now[0]))
    # Don't send a notice here, so a second job can run without the usual group cooldown.
    other = work(rig, {"matches": []})
    following = rig.app.work_one()
    assert other and following and not rig.app.work_one()
    states = [rig.app.status(ROOM, ALICE, rid) for rid in (other, following)]
    assert {(row["state"], row["reason"]) for row in states} == {("failed", "input_budget"), ("silent", "no_match")}
    assert len(rig.model.calls) == 1
    assert json.loads(rig.model.calls[0]["messages"][0]["content"])["sources"] == [[1, bodies[1]]]
    assert not rig.app.delivery.claim(ROOM, "desk")
