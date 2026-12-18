"""Native voice boundaries with fake rows, SDK export and microphone."""
from contextlib import contextmanager
from pathlib import Path

import pytest

from adapters.windows_wechat.voice import RecordingUnresolved
from adapters.windows_wechat.v3.bridge import Bridge
from adapters.windows_wechat.v3.desktop import Desktop
from adapters.windows_wechat.v3.messages import source_key
from evals.v3.desktop_fixture import Chat, ROOM, Window, row
from wechat_agent.v3.device import Device, Confirmation, Payload
from .http_support import running_gateway
from .test_speech import Speech, wav


def voice_row(**kwargs):
    return row("", **{"type": "语音", "shard": "m0", **kwargs})


@pytest.fixture
def native(tmp_path):
    from adapters.windows_wechat.v3.speech import VoiceExport
    chat, calls = Chat(), []
    chat.rows = [voice_row()]
    chat.clips = [dict(chat.rows[0])]
    chat.get_voice_rows = lambda peer, limit: chat.clips if peer == ROOM.peer else []

    def get(peer, local_id, *, shard, save_dir, to_wav):
        assert to_wav and peer == ROOM.peer and local_id == 100 and shard == "m0"
        path = Path(save_dir) / "voice.wav"
        calls.append(path)
        path.write_bytes(wav())
        return path

    return chat, calls, lambda download=get, **kw: VoiceExport(chat, ROOM, download, **kw)


def test_single_actor_single_source_and_cleanup_after_private_export(native):
    chat, calls, capture = native
    assert capture()(source_key("890"), "alice") == wav()
    assert len(calls) == 1 and not calls[0].exists()
    assert capture(alias=lambda key: "local:123")("local:123", "alice") == wav()
    assert not capture()(source_key("890"), "bob")
    assert not capture()(source_key("891"), "alice")
    assert len(calls) == 2


@pytest.mark.parametrize("change", [{"server_id": "777"}, {"shard": "m1"}, {"local_id": 9},
                                    {"download_status": 0}, {"shard": ""}])
def test_cannot_export_ambiguous_or_different_native_slot(native, change):
    chat, calls, capture = native
    chat.clips[0].update(change)
    assert not capture()(source_key("890"), "alice") and not calls


def test_refuse_duplicate_slot_wrong_sender_and_account_switch(native):
    chat, calls, capture = native
    chat.clips *= 2
    assert not capture()(source_key("890"), "alice") and not calls
    chat.clips.pop()
    chat.rows[0]["sender_username"] = ROOM.account
    assert not capture()(source_key("890"), "alice") and not calls
    chat.rows[0]["sender_username"] = "alice"

    def switch(*a, **kw):
        chat.account = "stranger"
        p = Path(kw["save_dir"]) / "voice.wav"
        p.write_bytes(wav())
        return p

    assert not capture(switch)(source_key("890"), "alice")


def test_refuse_paths_outside_private_export_directory(native, tmp_path):
    _, _, capture = native
    original = tmp_path / "original.wav"
    original.write_bytes(wav())
    assert not capture(lambda *a, **kw: original)(source_key("890"), "alice")
    assert original.read_bytes() == wav()


@pytest.fixture
def desktop():
    chat = Chat()
    window = Window(chat)
    return Desktop(chat, window, ROOM, chat.name, active=lambda _: window.active, gate=lambda: None,
                   timeout=0, settle=lambda: None), window, chat


VOICE = Payload(ROOM, "item", "", b"", wav())


@pytest.mark.parametrize("change,confirmed", [
    ({}, True), ({"type": "文本"}, False), ({"server_id": "0"}, False),
    ({"sender_username": "alice"}, False), ({"content": '<voicemsg voicelength="28000" />'}, False),
])
def test_native_voice_only_confirm_new_own_matching_rows(desktop, change, confirmed):
    desk, _, chat = desktop
    called = []

    def play(ui, title, clip):
        called.append(clip)
        chat.rows.append({**voice_row(sender_username=ROOM.account), **change})
        return True

    desk.play_voice = play
    assert desk.submit(VOICE) == (Confirmation(source_key("890")) if confirmed else None)
    assert called == [wav()]


def test_voice_requires_last_focus_and_unresolved_recorder_blocks_other_input(desktop):
    desk, window, chat = desktop
    desk.gate = lambda: setattr(window, "edit", "未完成的草稿")
    desk.play_voice = lambda *_: pytest.fail("played into a draft")
    assert not desk.submit(VOICE)
    window.edit = ""
    desk.gate = lambda: None

    def unresolved(*_):
        raise RecordingUnresolved()

    desk.play_voice = unresolved
    assert not desk.submit(VOICE)
    assert desk.state() == "input_unavailable"
    assert not desk.submit(Payload(ROOM, "other", "继续", b"")) and not window.count


def test_bridge_directed_voice_export_and_confirmed_speech_on_synthetic_desktop(rig, desktop, tmp_path):
    desk, window, chat = desktop
    rig.app.configure(ROOM, enabled=True)
    rig.app.set_voice(ROOM, input_enabled=True, output_enabled=True)
    rig.app.speech = Speech()
    exports = []

    @contextmanager
    def factory(copy, stop):
        yield lambda key, actor: exports.append((key, actor)) or wav()

    def play(ui, title, clip):
        chat.rows.append(voice_row(sender_username=ROOM.account, sort_seq=4, server_id=893, local_id=104))
        return True

    desk.play_voice = play
    with running_gateway(rig.app, register=False, scope=ROOM) as client, Device(tmp_path/"desk", client, ROOM, "desk") as d:
        bridge = Bridge(d, chat, desk, voice_factory=factory)
        try:
            bridge.tick()
            bridge.voice.finish(timeout=3)
            chat.rows.extend([row("@助手 ", sort_seq=2, server_id=891, local_id=102, create_time=rig.now[0]//1000),
                              voice_row(sort_seq=3, server_id=892, local_id=103, create_time=rig.now[0]//1000)])
            assert bridge.tick()["uploaded"] == 2
            bridge.voice.finish(timeout=3)
            assert exports == [(source_key("892"), "alice")]
            rig.model.replies = [{"action": "answer"}, {"text": "多喝水"}]
            run = rig.app.work_one()
            assert rig.app.speech.tts == [("多喝水", "longanyang")]
            assert bridge.tick()["delivery"] == "confirmed"
            assert rig.app.status(ROOM, "alice", run)["delivery"] == ["confirmed"]
            assert not bridge.tick()["uploaded"]
        finally:
            bridge.close()


def test_native_recording_marker_survives_interrupted_capture_and_prevents_second_attempt(tmp_path, desktop):
    from adapters.windows_wechat.v3.native import enable_voice
    desk, _, _ = desktop
    called = []

    def broken(ui, title, clip):
        called.append(True)
        raise RecordingUnresolved()

    enable_voice(desk, tmp_path, send=broken, probe=lambda: True)
    assert desk.submit(VOICE) is None and called
    desk.recording_unresolved = False
    enable_voice(desk, tmp_path, send=broken, probe=lambda: True)
    assert desk.state() == "input_unavailable" and len(called) == 1


def test_no_driver_disables_voice_and_clean_return_drops_transient_marker(tmp_path, desktop):
    from adapters.windows_wechat.v3.native import enable_voice
    desk, _, chat = desktop

    def good(ui, title, clip):
        chat.rows.append(voice_row(sender_username=ROOM.account))
        return True

    enable_voice(desk, tmp_path, send=good, probe=lambda: False)
    assert not desk.play_voice and desk.ready()
    enable_voice(desk, tmp_path, send=good, probe=lambda: True)
    assert desk.submit(VOICE) == Confirmation(source_key("890"))
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("args", [("--voice-output",), ("--voice-input",), ("--mode","receive","--voice-output")])
def test_check_and_receive_never_activate_microphone(args, tmp_path):
    from adapters.windows_wechat.v3.__main__ import main
    with pytest.raises(SystemExit):
        main(["--account", ROOM.account, "--peer", ROOM.peer, "--title", "测试小组", "--data", str(tmp_path), *args])
    assert not list(tmp_path.iterdir())
