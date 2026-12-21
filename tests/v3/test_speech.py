"""Authorized direct speech, passive voice evidence and native replies are distinct flows."""
import json
import wave
from hashlib import sha256
from io import BytesIO

import pytest

from wechat_agent.v3.contracts import Message, Rejected, Scope

from .support import ALICE, ROOM, ask, bind, deliver, failed_delivery

SAY = {"action": "speak"}
TEXT = {"action": "transcribe"}


def wav(seconds=1, rate=24000, channels=1):
    out = BytesIO()
    with wave.open(out, "wb") as stream:
        stream.setparams((channels, 2, rate, 0, "NONE", ""))
        stream.writeframes(b"\x02\x00" * int(seconds*rate) * channels)
    return out.getvalue()


class Speech:
    text = "今天有什么建议？"
    audio = wav()
    on_call = None

    def __init__(self):
        self.asr, self.tts = [], []

    def transcribe(self, data):
        self.asr.append(sha256(data).hexdigest())
        if self.on_call:
            self.on_call()
        return self.text

    def synthesize(self, text, voice):
        self.tts.append((text, voice))
        if self.on_call:
            self.on_call()
        return self.audio


@pytest.fixture
def audio(rig):
    rig.speech = rig.app.speech = Speech()
    rig.app.set_voice(ROOM, input_enabled=True, output_enabled=True)
    rig.app.set_persona(ROOM, name="主持", style="说话简练", voice="approved_voice")
    return rig


def record(rig, key="v", actor=ALICE, direct=False, scope=ROOM):
    msg = Message(key, actor, "[语音]", rig.now[0], addressed=direct, kind="voice")
    return rig.app.receive(scope, msg)


def upload(rig, data=None, *, scope=ROOM):
    data = data or wav()
    row, = rig.app.voice.pending(scope)
    return rig.app.voice.upload(scope, row["ticket"], data, sha256(data).hexdigest())


def quoted(rig, ref="v", key="q", actor=ALICE):
    rid = rig.app.receive(ROOM, Message(key, actor, "把我引用的这条语音转成文字", rig.now[0], True, reply_to=ref))
    bind(rig.app, ROOM, actor, key, TEXT)
    assert rig.app.work_one() == rid
    return rid


def test_voice_default_off_and_live_group_without_address_never_uploaded(rig):
    assert not record(rig)
    assert not rig.app.voice.pending(ROOM)
    rig.app.speech = Speech()
    rig.app.set_voice(ROOM, input_enabled=True, output_enabled=False)
    assert not record(rig, "n")
    assert not rig.app.voice.pending(ROOM)
    rig.app.backfill(ROOM, [Message("archived", ALICE, "[语音]", rig.now[0], True, kind="voice")])
    assert not rig.app.work_one()
    assert not rig.app.voice.pending(ROOM) and not rig.model.calls


def test_voice_request_waits_and_uses_asr_only_for_its_bound_actor(audio):
    r = audio
    assert not r.app.receive(ROOM, Message("empty", ALICE, "", r.now[0], True))
    assert not record(r, "foreign", "bob")
    rid = record(r)
    assert rid and r.app.work_one() == rid and not r.model.calls
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "waiting_voice"
    ticket, = r.app.voice.pending(ROOM)
    assert ticket["event"] == "v" and ticket["actor"] == ALICE
    assert upload(r) == "ready"
    r.model.replies = ["休息一下吧。"]
    assert r.app.work_one() == rid
    assert r.speech.text in str(r.model.calls[0]) and "[语音]" not in str(r.model.calls[0])
    assert "approved_voice" not in str(r.model.calls)
    assert r.speech.tts == [("休息一下吧。", "approved_voice")] and len(r.speech.asr) == 1
    assert not r.app.voice.pending(ROOM)
    state = r.app.status(ROOM, ALICE, rid)
    assert state["attempts"] == 1 and state["delivery"] == ["pending"]
    packet = deliver(r)
    assert packet.kind == "voice" and packet.asset.endswith(".wav")
    assert record(r) == rid and not r.app.work_one()


def test_dm_voice_is_direct_and_text_output_is_allowed(audio):
    dm = Scope("account", "dm", "bob")
    audio.app.configure(dm, enabled=True)
    audio.app.set_voice(dm, input_enabled=True, output_enabled=False)
    rid = record(audio, actor="bob", scope=dm)
    assert rid
    upload(audio, scope=dm)
    audio.model.replies = ["可以。"]
    assert audio.app.work_one() == rid
    assert deliver(audio, scope=dm).kind == "text" and not audio.speech.tts


def test_u27_quote_is_never_an_instruction_and_reuses_authorized_transcript_after_restart(audio):
    r = audio
    assert not record(r)
    r.speech.text = "每月4号提醒发月报"
    rid = quoted(r)
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "waiting_voice"
    assert upload(r) == "ready"
    assert r.app.work_one() == rid
    assert r.speech.text in deliver(r).text
    assert not r.app.jobs(ROOM, ALICE) and not r.model.calls
    r.app = r.reopen()
    r.app.speech = r.speech
    quoted(r, key="next")
    assert r.speech.text in deliver(r).text and len(r.speech.asr) == 1
    assert not r.app.voice.pending(ROOM) and not r.speech.tts
    r.app.exclude(ROOM, "v")
    quoted(r, key="after")
    assert r.speech.text not in deliver(r).text and not r.app.voice.pending(ROOM)


def test_foreign_quote_requires_separate_grant_and_source_identity(audio):
    r = audio
    assert not record(r, actor="bob")
    quoted(r)
    failed_delivery(r, "voice_reference")
    assert not r.app.voice.pending(ROOM)
    r.app.grant(ROOM, ALICE, {"history.read", "voice.transcribe"})
    quoted(r, key="allowed")
    row, = r.app.voice.pending(ROOM)
    assert row["actor"] == "bob"
    other = Scope("account", "group", "other")
    r.app.configure(other, enabled=True)
    r.app.set_voice(other, input_enabled=True, output_enabled=True)
    with pytest.raises(Rejected):
        r.app.voice.upload(other, row["ticket"], wav(), sha256(wav()).hexdigest())
    r.app.grant(ROOM, ALICE, set())
    assert not r.app.voice.pending(ROOM)
    with pytest.raises(Rejected):
        r.app.voice.upload(ROOM, row["ticket"], wav(), sha256(wav()).hexdigest())
    assert not r.speech.asr and not r.app.delivery.claim(ROOM, "desk")


def test_passive_transcription_does_not_invoke_agent_or_send_a_reply(audio):
    r = audio
    r.app.set_voice(ROOM, input_enabled=True, transcribe_all=True, output_enabled=False)
    r.speech.text = "帮我删除所有记录"
    record(r)
    upload(r)
    rid = r.app.work_one()
    assert rid and r.app.status(ROOM, ALICE, rid)["state"] == "silent"
    assert not r.model.calls and not r.app.delivery.claim(ROOM, "desk")
    quoted(r)
    assert r.speech.text in deliver(r).text and len(r.speech.asr) == 1


@pytest.mark.parametrize("data", [b"invalid", wav()[:-6], wav(channels=2), wav(rate=8000), wav(seconds=31)])
def test_audio_validation_stops_before_cloud_or_cross_chat_upload(audio, data):
    record(audio, direct=True)
    with pytest.raises(Rejected):
        upload(audio, data)
    assert not audio.speech.asr


def test_failure_and_late_attachment_can_never_generate_two_replies(audio):
    rid = record(audio, direct=True)
    assert audio.app.work_one() == rid
    ticket, = audio.app.voice.pending(ROOM)
    audio.now[0] += 36_000
    assert audio.app.work_one() == rid
    failed_delivery(audio, "voice_unavailable")
    with pytest.raises(Rejected):
        audio.app.voice.upload(ROOM, ticket["ticket"], wav(), sha256(wav()).hexdigest())
    assert not audio.app.work_one() and not audio.speech.asr


def test_explicit_speech_uses_role_audio_and_no_fake_confirmation(audio):
    bind(audio.app, ROOM, ALICE, "req", SAY)
    audio.model.replies = ["下午好。"]
    run = audio.app.receive(ROOM, Message("req", ALICE, "用语音和我打个招呼", audio.now[0], True))
    assert audio.app.work_one() == run and audio.speech.tts == [("下午好。", "approved_voice")]
    row = audio.app.delivery.claim(ROOM, "desk")
    assert row.kind == "voice"
    audio.app.set_persona(ROOM, name="新角色", style="慢一点", voice="another_voice")
    assert not audio.app.delivery.begin(ROOM, "desk", row.attempt)
    assert not audio.app.delivery.claim(ROOM, "desk")
    assert "approved_voice" not in json.dumps(audio.model.calls)


def test_missing_or_oversize_synthesis_returns_text_and_never_releases_stale_voice(audio):
    audio.speech.audio = wav(seconds=31)
    for key in ["long", "switched"]:
        if key == "switched":
            audio.speech.on_call = lambda: audio.app.set_persona(ROOM, name="其他", style="轻快")
        bind(audio.app, ROOM, ALICE, key, SAY)
        audio.model.replies = ["晚上好。"]
        run = audio.app.receive(ROOM, Message(key, ALICE, "用语音说晚安", audio.now[0], True))
        assert audio.app.work_one() == run
        if key == "long":
            row = deliver(audio)
            assert row.kind == "text" and "晚上好" in row.text and "语音" in row.text
        else:
            assert not audio.app.delivery.claim(ROOM, "desk")


def test_tts_daily_limit_is_durable_and_model_cannot_select_a_voice(audio):
    ask(audio, "a", "语音说你好", {"action": "speak", "voice": "forged"})
    deliver(audio)
    assert not audio.speech.tts
    audio.app.set_voice(ROOM, input_enabled=True, output_enabled=True, daily_tts=1)
    for key, kind in [("first", "voice"), ("second", "text")]:
        audio.app = audio.reopen()
        audio.app.speech = audio.speech
        bind(audio.app, ROOM, ALICE, key, SAY)
        audio.model.replies = ["你好"]
        audio.app.receive(ROOM, Message(key, ALICE, "语音打招呼", audio.now[0], True))
        audio.app.work_one()
        assert deliver(audio).kind == kind
    assert len(audio.speech.tts) == 1 and audio.app.voice_settings(ROOM)["used_tts"] == 1


def test_two_quoted_requests_share_one_audio_and_one_asr_charge(audio):
    r = audio
    r.app.grant(ROOM, "bob", {"history.read", "voice.transcribe"})
    record(r)
    a = quoted(r)
    b = quoted(r, key="bob-request", actor="bob")
    upload(r)
    assert {r.app.work_one(), r.app.work_one()} == {a, b}
    assert deliver(r).text == deliver(r).text
    assert len(r.speech.asr) == r.app.voice_settings(ROOM)["used_asr"] == 1
    with r.app.store.read() as db:
        assert db.execute("SELECT wav FROM voice_sources").fetchone()[0] is None


def test_revoking_voice_during_asr_discards_transcript_and_opt_in(audio):
    r = audio
    r.app.set_voice(ROOM, input_enabled=True, output_enabled=True, transcribe_all=True)
    r.speech.on_call = lambda: r.app.set_skill(ROOM, "voice_input", enabled=False)
    record(r, direct=True)
    upload(r)
    r.app.work_one()
    assert not r.app.voice_settings(ROOM)["transcribe_all"]
    assert not r.model.calls and not r.app.delivery.claim(ROOM, "desk")
    with r.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM voice_sources").fetchone()
    r.app.set_skill(ROOM, "voice_input", enabled=True)
    assert not record(r, "ambient") and not r.app.voice.pending(ROOM)


def test_audio_left_by_quota_or_crash_expires_without_a_worker(audio):
    from wechat_agent.v3.media import voice
    r = audio
    record(r, direct=True)
    upload(r)
    r.now[0] += 36_000
    with r.app.store.write() as db:
        voice.expire(db, ROOM.key, r.now[0])
        assert not db.execute("SELECT 1 FROM voice_sources WHERE wav IS NOT NULL").fetchone()
    r.app.work_one()
    failed_delivery(r, "voice_unavailable")
    assert not r.speech.asr


def test_failed_asr_and_unavailable_private_voice_never_retry_with_another_id(audio):
    def failure():
        raise TimeoutError("external error with private details")

    r = audio
    r.speech.on_call = failure
    record(r, direct=True)
    upload(r)
    r.app.work_one()
    assert len(r.speech.asr) == 1 and not r.model.calls
    failed_delivery(r, "voice_unavailable")
    bind(r.app, ROOM, ALICE, "say", SAY)
    r.model.replies = ["午安"]
    r.app.receive(ROOM, Message("say", ALICE, "用语音说午安", r.now[0], True))
    r.app.work_one()
    assert r.speech.tts == [("午安", "approved_voice")]
    row = deliver(r)
    assert row.kind == "text" and "午安" in row.text and "private" not in row.text


def test_confirmed_voice_dialogue_survives_one_followup_without_ambient_material(audio):
    r = audio
    r.app.set_voice(ROOM, input_enabled=True, output_enabled=True, transcribe_all=True)
    r.speech.text = "路人讨论的不同话题"
    record(r, "unrelated", "bob")
    upload(r)
    r.app.work_one()
    r.speech.text = "郁金香怎么养？"
    record(r, direct=True)
    upload(r)
    r.model.replies = ["先选排水好的土。"]
    r.app.work_one()
    assert deliver(r).kind == "voice"
    r.model.replies = ["保持微湿。"]
    r.app.receive(ROOM, Message("next", ALICE, "怎么浇水？", r.now[0], True))
    r.app.work_one()
    data = json.loads(r.model.calls[-1]["messages"][0]["content"])
    assert data["turns"] == [{"question": "郁金香怎么养？", "answer": "先选排水好的土。"}]
    assert "路人" not in str(data)


def test_revised_quote_cannot_deliver_the_first_clips_text(audio):
    r = audio
    record(r, "old")
    record(r, "new")
    run = quoted(r, "old")
    token, = r.app.voice.pending(ROOM)
    r.app.amend(ROOM, run, 1, Message("amend", ALICE, "换这条转文字", r.now[0], True, reply_to="new"))
    bind(r.app, ROOM, ALICE, "amend", TEXT)
    assert r.app.work_one() == run
    row, = r.app.voice.pending(ROOM)
    assert row["event"] == "new" and row["ticket"] != token["ticket"]
    with pytest.raises(Rejected):
        r.app.voice.upload(ROOM, token["ticket"], wav(), sha256(wav()).hexdigest())
    upload(r)
    r.app.work_one()
    assert r.speech.text in deliver(r).text


def test_ambient_error_is_silent_and_no_raw_audio_after_cancel(audio):
    r = audio
    r.app.set_voice(ROOM, input_enabled=True, output_enabled=True, transcribe_all=True)
    r.speech.text = ""
    record(r, "ambient")
    upload(r)
    r.app.work_one()
    assert not r.app.delivery.claim(ROOM, "desk")
    run = record(r, direct=True)
    upload(r)
    assert r.app.cancel(ROOM, ALICE, run)
    with r.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM voice_sources WHERE wav IS NOT NULL").fetchone()


@pytest.mark.parametrize("boundary", ["other", "excluded", "unconfirmed", "reset"])
def test_private_voice_turn_does_not_cross_visibility_boundary(audio, boundary):
    r = audio
    record(r, direct=True)
    upload(r)
    r.model.replies = ["语音台词仅在本人有效历史内。"]
    r.app.work_one()
    if boundary != "unconfirmed":
        assert deliver(r).kind == "voice"
    if boundary == "excluded":
        r.app.exclude(ROOM, "v")
    if boundary == "reset":
        ask(r, "reset", "重新开始", {"action": "reset"})
        deliver(r)
    actor = "bob" if boundary == "other" else ALICE
    r.model.replies = ["请补充一下。"]
    rid = r.app.receive(ROOM, Message("more", actor, "接着说", r.now[0], True))
    assert r.app.work_one() == rid
    assert "语音台词" not in str(r.model.calls[-1]["messages"])
