"""Synthetic speech over the real client. No real audio, keys or remote requests."""
import json

import httpx
import pytest

from wechat_agent.v3.access import bind_local
from wechat_agent.v3.app import Application
from wechat_agent.v3.storage import capabilities

from .support import ROOM, ALICE, deliver
from .test_speech import record, upload, wav


def test_create_once_with_input_does_not_regrant_or_enable_all_on_restart(tmp_path):
    app = Application(tmp_path, provider=None)
    try:
        bind_local(app.store, ROOM, ALICE, voice_input=True)
        assert app.voice_settings(ROOM)["input_enabled"]
        assert not app.voice_settings(ROOM)["transcribe_all"]
        with app.store.read() as db:
            assert "voice.transcribe" in capabilities(db, ROOM.key, ALICE)
        app.grant(ROOM, ALICE, set())
        bind_local(app.store, ROOM, ALICE, voice_output=True)
        assert not app.voice_settings(ROOM)["output_enabled"]
        with app.store.read() as db:
            assert "voice.transcribe" not in capabilities(db, ROOM.key, ALICE)
    finally:
        app.close()


def test_service_requires_explicit_provider_and_server_key(rig, monkeypatch):
    from wechat_agent.v3.providers import speech_for
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    with speech_for(False, False) as speech:
        assert speech is None
    with pytest.raises(ValueError):
        with speech_for(True, False):
            pytest.fail("missing key")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "dummy")
    with speech_for(False, True) as speech:
        rig.app.speech = speech
        rig.app.set_voice(ROOM, input_enabled=True, output_enabled=True)
        record(rig, direct=True)
        assert not rig.app.voice.pending(ROOM)
        assert not rig.app.voice_settings(ROOM)["input_available"]
        assert rig.app.voice_settings(ROOM)["output_available"]


def test_beijing_voice_binding_and_untrusted_result_uses_text(rig, monkeypatch):
    from wechat_agent.v3.providers import speech_for
    calls = []
    monkeypatch.setenv("DASHSCOPE_API_KEY", "dummy")

    def handle(request):
        assert request.url.host == "dashscope.aliyuncs.com"
        assert request.headers["authorization"] == "Bearer dummy"
        body = json.loads(request.content)
        calls.append(body["model"])
        if body["model"] == "qwen3-asr-flash":
            return httpx.Response(200, json={"choices": [{"message": {"content": "你好"}}]})
        assert body["input"]["voice"] == "longanyang" and body["input"]["sample_rate"] == 24000
        return httpx.Response(200, json={"output": {"audio": {"url": "https://example.org/bad"}}})

    with speech_for(True, True, transport=httpx.MockTransport(handle)) as speech:
        rig.app.speech = speech
        rig.app.set_voice(ROOM, input_enabled=True, output_enabled=True)
        record(rig, direct=True)
        upload(rig, wav())
        rig.model.replies = [{"action": "answer"}, {"text": "你好呀。"}]
        rig.app.work_one()
        assert calls == ["qwen3-asr-flash", "cosyvoice-v3-flash"]
        msg = deliver(rig)
        assert msg.kind == "text" and "你好呀" in msg.text and "example.org" not in msg.text
        assert "dummy" not in json.dumps(rig.model.calls)
