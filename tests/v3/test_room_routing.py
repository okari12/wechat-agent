"""Arrival, admission, assistant handoff and the last moment before a device actually submits."""

import json

import pytest

from wechat_agent.v3.intake.burst import QUIET_MS

from .native_support import run
from .support import ALICE, ROOM, deliver
from .test_participation import SKIP, post

Q = "今天在哪个厅？"
PROACTIVE = ["主动提议东厅。"]


@pytest.mark.parametrize("phase", ["skipped", "queued", "inferring", "pending", "leased", "failed"])
def test_explicit_mention_claims_the_unanswered_question_only_once(trial, phase):
    r = trial
    r.app.set_participation(ROOM, free=True)
    old = post(r, "topic", Q)
    assert old
    explicit = []

    def ping():
        explicit.append(post(r, "ping", "", direct=True, delay=1200))
        return PROACTIVE[0]

    attempt = None
    if phase != "queued":
        r.model.replies = [SKIP] if phase == "skipped" else [ping] if phase == "inferring" else PROACTIVE[:]
        assert r.app.work_one() == old
    if phase == "leased":
        attempt = r.app.delivery.claim(ROOM, "desk").attempt
    elif phase == "failed":
        packet = r.app.delivery.claim(ROOM, "desk")
        assert r.app.delivery.receipt(ROOM, "desk", packet.attempt, "failed") == "failed"
    if phase != "inferring":
        ping()
    (rid,) = explicit
    assert rid and rid != old
    assert post(r, "ping", "", direct=True) == rid
    if attempt:
        assert not r.app.delivery.begin(ROOM, "desk", attempt)
    assert r.app.participation(ROOM)["used"] == 0
    r.model.replies = ["今天在西厅。"]
    assert r.app.work_one() == rid
    body = json.loads(r.model.calls[-1]["messages"][0]["content"])
    assert body["request"] == Q and "主动提议" not in str(body)
    assert deliver(r).text == "今天在西厅。"
    assert not r.app.work_one() and not r.app.delivery.claim(ROOM, "desk")
    r.model.replies = ["我刚才回答的是西厅。"]
    run(r, "我刚才问什么？", key="follow")
    previous = json.loads(r.model.calls[-1]["messages"][0]["content"])["turns"]
    assert previous == [{"question": Q, "answer": "今天在西厅。"}]


@pytest.mark.parametrize("state", ["submitting", "uncertain", "confirmed"])
def test_no_second_opinion_once_submission_has_begun(trial, state):
    r = trial
    r.app.set_participation(ROOM, free=True)
    r.model.replies = PROACTIVE[:]
    assert post(r, "topic", Q) == r.app.work_one()
    packet = r.app.delivery.claim(ROOM, "desk")
    assert packet and r.app.delivery.begin(ROOM, "desk", packet.attempt)
    if state != "submitting":
        r.app.delivery.receipt(ROOM, "desk", packet.attempt, state)
    assert not post(r, "ping", "", direct=True, delay=2000)
    assert not post(r, "late", "别的事", delay=100)
    assert not r.app.work_one() and len(r.model.calls) == 1
    call = r.model.calls[0]
    assert not call["tools"] and call["timeout_s"] <= 8


@pytest.mark.parametrize("leased", [False, True])
@pytest.mark.parametrize("speaker", [ALICE, "bob"])
def test_proactive_packet_checks_for_follow_up_before_submission(trial, leased, speaker):
    r = trial
    r.app.set_participation(ROOM, free=True)
    r.model.replies = PROACTIVE[:]
    rid = post(r, "topic", Q)
    assert rid and r.app.work_one() == rid
    packet = r.app.delivery.claim(ROOM, "desk") if leased else None
    assert not post(r, "advance", "找到了，在西厅。", actor=speaker, delay=1000)
    if leased:
        assert packet and not r.app.delivery.begin(ROOM, "desk", packet.attempt)
    assert not r.app.delivery.claim(ROOM, "desk")
    assert r.app.status(ROOM, ALICE, rid)["delivery"] == ["cancelled"]
    assert r.app.participation(ROOM)["used"] == 0


def test_question_mark_does_not_split_a_still_collecting_correction(trial):
    r = trial
    r.app.merge_ms = QUIET_MS
    rid = post(r, "first", "写个周四开会的通知", direct=True)
    assert rid and post(r, "pause", "？", delay=100) == rid
    assert post(r, "update", "不对，改成周五。", delay=100) == rid
    r.now[0] += QUIET_MS
    r.model.replies = ["周五开会，请大家准时参加。"]
    assert r.app.work_one() == rid and not r.app.work_one()
    assert "改成周五" in json.loads(r.model.calls[0]["messages"][0]["content"])["request"]
    assert "周五" in deliver(r).text and not r.app.delivery.claim(ROOM, "desk")
    assert len(r.model.calls) == 1
    with r.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM diagnostic_refs").fetchone()
