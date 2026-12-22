"""Authorized direct speech, passive voice evidence and native replies are distinct flows."""
import json
import wave
from hashlib import sha256
from io import BytesIO

import pytest

from wechat_agent.v3.contracts import Message

from .support import ALICE, ROOM, ask, bind, deliver

SAY = {"action": "speak"}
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


def test_confirmed_voice_dialogue_survives_one_followup_without_ambient_material(audio):
    audio.app.set_voice(ROOM, input_enabled=True, output_enabled=True, transcribe_all=True)
    audio.speech.text = "路人讨论的不同话题"
    record(audio, "unrelated", "bob")
    upload(audio)
    audio.app.work_one()
    audio.speech.text = "郁金香怎么养？"
    record(audio, direct=True)
    upload(audio)
    audio.model.replies = ["先选排水好的土。"]
    audio.app.work_one()
    assert deliver(audio).kind == "voice"
    audio.model.replies = ["保持微湿。"]
    audio.app.receive(ROOM, Message("next", ALICE, "怎么浇水？", audio.now[0], True))
    audio.app.work_one()
    data = json.loads(audio.model.calls[-1]["messages"][0]["content"])
    assert data["turns"] == [{"question": "郁金香怎么养？", "answer": "先选排水好的土。"}]
    assert "路人" not in str(data)


@pytest.mark.parametrize("boundary", ["other", "excluded", "unconfirmed", "reset"])
def test_private_voice_turn_does_not_cross_visibility_boundary(audio, boundary):
    record(audio, direct=True)
    upload(audio)
    audio.model.replies = ["语音台词仅在本人有效历史内。"]
    audio.app.work_one()
    if boundary != "unconfirmed":
        assert deliver(audio).kind == "voice"
    if boundary == "excluded":
        audio.app.exclude(ROOM, "v")
    if boundary == "reset":
        ask(audio, "reset", "重新开始", {"action": "reset"})
        deliver(audio)
    actor = "bob" if boundary == "other" else ALICE
    audio.model.replies = ["请补充一下。"]
    rid = audio.app.receive(ROOM, Message("more", actor, "接着说", audio.now[0], True))
    assert audio.app.work_one() == rid
    assert "语音台词" not in str(audio.model.calls[-1]["messages"])
