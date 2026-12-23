"""Arrival, admission, assistant handoff and the last moment before a device actually submits."""

import json

import pytest

from wechat_agent.v3.contracts import Message
from wechat_agent.v3.intake.burst import QUIET_MS

from .native_support import run
from .support import ALICE, ROOM, deliver

SKIP = "[静默]"


def post(rig, key, text, *, actor=ALICE, delay=0, direct=False, reply="", scope=ROOM):
    rig.now[0] += delay
    return rig.app.receive(scope, Message(key, actor, text, rig.now[0], direct, reply_to=reply))


Q = "今天在哪个厅？"
PROACTIVE = ["主动提议东厅。"]


@pytest.mark.parametrize("phase", ["skipped", "queued", "inferring", "pending", "leased", "failed"])
def test_explicit_mention_claims_the_unanswered_question_only_once(trial, phase):
    trial.app.set_participation(ROOM, free=True)
    old = post(trial, "topic", Q)
    assert old
    explicit = []

    def ping():
        explicit.append(post(trial, "ping", "", direct=True, delay=1200))
        return PROACTIVE[0]

    attempt = None
    if phase != "queued":
        trial.model.replies = [SKIP] if phase == "skipped" else [ping] if phase == "inferring" else PROACTIVE[:]
        assert trial.app.work_one() == old
    if phase == "leased":
        attempt = trial.app.delivery.claim(ROOM, "desk").attempt
    elif phase == "failed":
        packet = trial.app.delivery.claim(ROOM, "desk")
        assert trial.app.delivery.receipt(ROOM, "desk", packet.attempt, "failed") == "failed"
    if phase != "inferring":
        ping()
    (rid,) = explicit
    assert rid and rid != old
    assert post(trial, "ping", "", direct=True) == rid
    if attempt:
        assert not trial.app.delivery.begin(ROOM, "desk", attempt)
    assert trial.app.participation(ROOM)["used"] == 0
    trial.model.replies = ["今天在西厅。"]
    assert trial.app.work_one() == rid
    body = json.loads(trial.model.calls[-1]["messages"][0]["content"])
    assert body["request"] == Q and "主动提议" not in str(body)
    assert deliver(trial).text == "今天在西厅。"
    assert not trial.app.work_one() and not trial.app.delivery.claim(ROOM, "desk")
    trial.model.replies = ["我刚才回答的是西厅。"]
    run(trial, "我刚才问什么？", key="follow")
    previous = json.loads(trial.model.calls[-1]["messages"][0]["content"])["turns"]
    assert previous == [{"question": Q, "answer": "今天在西厅。"}]


@pytest.mark.parametrize("state", ["submitting", "uncertain", "confirmed"])
def test_no_second_opinion_once_submission_has_begun(trial, state):
    trial.app.set_participation(ROOM, free=True)
    trial.model.replies = PROACTIVE[:]
    assert post(trial, "topic", Q) == trial.app.work_one()
    packet = trial.app.delivery.claim(ROOM, "desk")
    assert packet and trial.app.delivery.begin(ROOM, "desk", packet.attempt)
    if state != "submitting":
        trial.app.delivery.receipt(ROOM, "desk", packet.attempt, state)
    assert not post(trial, "ping", "", direct=True, delay=2000)
    assert not post(trial, "late", "别的事", delay=100)
    assert not trial.app.work_one() and len(trial.model.calls) == 1
    call = trial.model.calls[0]
    assert not call["tools"] and call["timeout_s"] <= 8


@pytest.mark.parametrize("leased", [False, True])
@pytest.mark.parametrize("speaker", [ALICE, "bob"])
def test_proactive_packet_checks_for_follow_up_before_submission(trial, leased, speaker):
    trial.app.set_participation(ROOM, free=True)
    trial.model.replies = PROACTIVE[:]
    rid = post(trial, "topic", Q)
    assert rid and trial.app.work_one() == rid
    packet = trial.app.delivery.claim(ROOM, "desk") if leased else None
    assert not post(trial, "advance", "找到了，在西厅。", actor=speaker, delay=1000)
    if leased:
        assert packet and not trial.app.delivery.begin(ROOM, "desk", packet.attempt)
    assert not trial.app.delivery.claim(ROOM, "desk")
    assert trial.app.status(ROOM, ALICE, rid)["delivery"] == ["cancelled"]
    assert trial.app.participation(ROOM)["used"] == 0


def test_question_mark_does_not_split_a_still_collecting_correction(trial):
    trial.app.merge_ms = QUIET_MS
    rid = post(trial, "first", "写个周四开会的通知", direct=True)
    assert rid and post(trial, "pause", "？", delay=100) == rid
    assert post(trial, "update", "不对，改成周五。", delay=100) == rid
    trial.now[0] += QUIET_MS
    trial.model.replies = ["周五开会，请大家准时参加。"]
    assert trial.app.work_one() == rid and not trial.app.work_one()
    assert "改成周五" in json.loads(trial.model.calls[0]["messages"][0]["content"])["request"]
    assert "周五" in deliver(trial).text and not trial.app.delivery.claim(ROOM, "desk")
    assert len(trial.model.calls) == 1
    with trial.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM diagnostic_refs").fetchone()


@pytest.mark.parametrize("text", ["换一个视频", "照片呢", "让你找奶家人照片 又不是发视频"])
def test_confirmed_same_speaker_continues_without_proactive_lottery(trial, text):
    trial.app.set_participation(ROOM, free=True)
    trial.model.replies = ["上一条回复", "这就接着看。"]
    run(trial, "给我找三张照片")
    trial.now[0] += 120_000  # Count from receipt, never from original admission.
    deliver(trial)
    rid = post(trial, "correction", text, delay=90_000)
    assert rid and trial.app.work_one() == rid
    with trial.app.store.read() as db:
        assert db.execute("SELECT request_key FROM runs WHERE id=?", (rid,)).fetchone()[0] == "follow:correction"
    prompt = json.loads(trial.model.calls[-1]["messages"][0]["content"])
    assert prompt["request"] == text and [m["text"] for m in prompt["nearby"]] == ["给我找三张照片", "上一条回复"]
    assert deliver(trial).text == "这就接着看。"
    assert not trial.app.participation(ROOM)["used"]


@pytest.mark.parametrize("case", ["expired", "other", "interrupted", "mention", "quote", "pending", "unknown", "reset"])
def test_implicit_continuation_requires_an_uninterrupted_owned_receipt(trial, case):
    trial.model.replies = ["之前的答复"]
    run(trial, "找三张照片")
    if case != "pending":
        deliver(trial, "uncertain" if case == "unknown" else "confirmed")
    if case in ("interrupted", "quote"):
        assert not post(trial, "b", "别人的话", actor="bob")
    if case == "reset":
        with trial.app.store.write() as db:
            db.execute("INSERT INTO conversation_resets VALUES(?,?,1)", (ROOM.key, ALICE))
    assert not post(trial, "again", "照片呢 @小王" if case == "mention" else "照片呢",
                    actor="bob" if case == "other" else ALICE,
                    reply="b" if case == "quote" else "", delay=90_001 if case == "expired" else 100)
    assert not trial.app.work_one()
