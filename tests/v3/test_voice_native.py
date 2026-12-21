"""Verified direct ASR and the waiting native run share an identity and budget."""

import pytest

from wechat_agent.v3.contracts import Message

from .native_support import last_tool, tools
from .support import ALICE, ROOM, deliver
from .test_speech import Speech, record, upload


@pytest.fixture
def spoken(trial):
    trial.speech = trial.app.speech = Speech()
    trial.app.set_voice(ROOM, input_enabled=True, output_enabled=True)
    return trial


def wait(r):
    rid = record(r, direct=True)
    assert r.app.work_one() == rid
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "waiting_voice"
    assert not r.model.calls
    return rid


@pytest.mark.parametrize("valid", [True, False])
def test_direct_native_resume_and_actual_delivery(spoken, valid):
    r = spoken
    start = r.now[0]
    rid = wait(r)
    if not valid:
        r.speech.audio = b"invalid"
    r.now[0] += 5000
    upload(r)
    r.model.replies = ["不妨出去走走。"]
    assert r.app.work_one() == rid
    with r.app.store.read() as db:
        row = db.execute("SELECT started FROM read_runs WHERE run=?", (rid,)).fetchone()
        assert row["started"] == start
    (call,) = r.model.calls
    assert r.speech.text in str(call["messages"]) and "[语音]" not in str(call["messages"])
    packet = deliver(r)
    assert packet.kind == ("voice" if valid else "text")
    assert len(r.speech.tts) == 1
    if not valid:
        assert "不妨出去走走" in packet.text and "先发文字" in packet.text


def test_ambient_transcript_is_not_a_request(spoken):
    r = spoken
    r.app.set_voice(ROOM, input_enabled=True, output_enabled=True, transcribe_all=True)
    r.speech.text = "每月四号提醒我交报告"
    rid = record(r, actor="bob")
    upload(r)
    assert r.app.work_one() == rid
    with r.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM read_runs WHERE run=?", (rid,)).fetchone()
    assert not r.model.calls and not r.speech.tts and not r.app.jobs(ROOM, "bob")


def test_cancel_pending_voice_without_inference(spoken):
    r = spoken
    rid = wait(r)
    r.app.receive(ROOM, Message("cancel", ALICE, "停止", r.now[0], True, reply_to="v"))
    assert r.app.work_one() == rid
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "user_cancelled"
    assert not r.speech.asr and not r.model.calls and not r.app.voice.pending(ROOM)


def test_amendment_waits_for_actual_transcript(spoken):
    r = spoken
    rid = wait(r)
    r.app.receive(ROOM, Message("change", ALICE, "补充一下，只说一句", r.now[0], True))
    assert r.app.work_one() == rid
    assert not r.app.work_one() and not r.model.calls
    upload(r)
    r.model.replies = ['{"relation":"amend"}', "早点休息。"]
    assert r.app.work_one() == rid
    assert r.speech.text in str(r.model.calls[0]["messages"])
    assert r.app.work_one() == rid
    assert len(r.speech.asr) == 1
    assert "只说一句" in str(r.model.calls[-1]["messages"])
    assert "早点休息" in deliver(r).text


def test_native_voice_can_use_authorized_history(spoken):
    r = spoken
    r.speech.text = "上次露营怎么说的？"
    r.app.receive(ROOM, Message("history", "bob", "露营地点在南山", r.now[0]))
    rid = wait(r)
    upload(r)
    r.model.replies = [tools(("find", "recall", {"collections": ["chat"], "query": "露营"})), "地点在南山。"]
    assert r.app.work_one() == rid
    assert "露营地点在南山" in str(r.model.calls[-1]["messages"])
    assert "南山" in deliver(r).text


def test_do_not_authorize_a_clipped_request(spoken):
    r = spoken
    r.speech.text = "联网查资料" + "甲" * 2000 + "不用查了"
    rid = wait(r)
    upload(r)
    assert r.app.work_one() == rid
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "voice_unavailable"
    assert not r.model.calls and not r.web.calls


def test_revocation_during_native_asr_discards_input(spoken):
    r = spoken
    rid = wait(r)
    upload(r)
    r.speech.on_call = lambda: r.app.set_voice(ROOM, input_enabled=False, output_enabled=False)
    assert r.app.work_one() == rid
    assert not r.model.calls and not r.speech.tts
    assert not r.app.delivery.claim(ROOM, "desk")


def test_stop_during_asr_precedes_tool_discovery(spoken):
    r = spoken
    rid = wait(r)
    upload(r)
    r.speech.on_call = lambda: r.app.receive(ROOM, Message("stop", ALICE, "先别做了", r.now[0], True))
    assert r.app.work_one() == rid
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "user_cancelled"
    assert not r.model.calls and not r.speech.tts


@pytest.fixture
def scheduling(spoken):
    from dataclasses import replace

    spoken.app.native_read = replace(spoken.app.native_read, actions=True)
    spoken.app.grant(ROOM, ALICE, {"schedule.repeat", "history.read", "voice.transcribe"})
    return spoken


def test_direct_speech_reminder_has_only_a_text_receipt(scheduling):
    from .test_read_proposals import REQUEST, plan

    r = scheduling
    r.speech.text = REQUEST
    rid = wait(r)
    upload(r)
    r.model.replies = [plan(), "请以回执为准"]
    assert r.app.work_one() == rid
    (job,) = r.app.jobs(ROOM, ALICE)
    assert job.text == "发月报" and job.rule["day"] == 4
    packet = deliver(r)
    assert packet.kind == "text" and "已设置" in packet.text and not r.speech.tts


def test_missing_time_in_speech_does_not_create(scheduling):
    r = scheduling
    r.speech.text = "明天提醒我开会"
    rid = wait(r)
    upload(r)
    r.model.replies = [tools(("ask", "schedule", {"op": "create"})), "明早几点叫你？"]
    assert r.app.work_one() == rid
    packet = deliver(r)
    assert last_tool(r)["safe_code"] == "reminder_missing_time" and packet.text == "明早几点叫你？"
    assert not r.app.jobs(ROOM, ALICE)


def test_quoted_voice_does_not_authorize_schedule(scheduling):
    from .test_read_proposals import REQUEST, plan

    r = scheduling
    r.app.set_voice(ROOM, input_enabled=True, output_enabled=True, transcribe_all=True)
    r.speech.text = REQUEST
    rid = record(r, actor="bob")
    upload(r)
    assert r.app.work_one() == rid
    r.model.replies = [plan(), "那条是语音转述。"]
    question = Message("q", ALICE, "上面的语音说了什么？", r.now[0], True, reply_to="v")
    assert r.app.receive(ROOM, question) == r.app.work_one()
    assert not r.app.jobs(ROOM, ALICE) and not r.app.jobs(ROOM, "bob")
    assert last_tool(r)["safe_code"] != "ok" and "已设置" not in deliver(r).text
