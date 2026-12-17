import base64
from dataclasses import replace
import io
import json
import wave

import pytest

from console_fixtures import panel
from wechat_agent.console.server import Conflict, PublicError
from wechat_agent.core.voice_bindings import bind_voice, bound_voice
from wechat_agent.core.voice_profile import load_profile
from wechat_agent.providers.dashscope_voice import DashScopeVoice


def test_switch_voice_is_reversible_overlay_and_never_discloses_or_changes_binding(panel):
    from wechat_agent.console.panel import OnlinePanel
    rt = panel.rt
    cfg = rt.config
    (cfg.personas_dir / "keqing.md").write_text("---\nvoice_id: longanhuan\n---\nrole")
    bind_voice(cfg, "keqing", "private-voice")
    original = panel.dispatch("voice", {"persona":"keqing"})
    assert original["locked"] and original["selected"] == "original"
    assert "private-voice" not in json.dumps(original)
    save = dict(persona="keqing", revision=original["revision"], selected="longanyang", rate=1.25)
    view = panel.dispatch("voice", save)
    assert not view["locked"] and view["rate"] == 1.25
    assert load_profile(cfg, "keqing").voice == "longanyang"
    assert bound_voice(cfg, "keqing") == "private-voice"
    assert load_profile(cfg, "assistant").rate == 1
    with pytest.raises(Conflict):
        panel.dispatch("voice", save)
    rt.config = replace(cfg, voice_profiles={})
    again = OnlinePanel(rt)
    assert again.dispatch("voice", dict(persona="keqing")) == view
    assert load_profile(rt.config, "keqing").voice == "longanyang"
    assert again.dispatch("voice", dict(persona="keqing", revision=view["revision"], reset=True)) == original
    assert load_profile(rt.config, "keqing").locked
    assert load_profile(rt.config, "keqing").voice == "private-voice"


@pytest.mark.parametrize("invalid", [dict(selected="not-registered"), dict(rate=True), dict(rate=4),
                                      dict(rate=float("nan")), dict(unbind=True), dict(persona="../a")])
def test_voice_rejects_unverified_targets_and_unsafe_input(panel, invalid):
    view = panel.dispatch("voice", dict(persona="sample"))
    body = dict(persona="sample", revision=view["revision"], selected="longanyang", rate=1)
    with pytest.raises(PublicError):
        panel.dispatch("voice", dict(body, **invalid))
    assert panel.dispatch("voice", dict(persona="sample")) == view


def test_registration_checks_account_and_blocks_pending_voice_before_use(panel, monkeypatch):
    monkeypatch.setattr(DashScopeVoice, "voice_status", lambda *args: "PENDING")
    item = dict(name="Studio", id="private-voice")
    with pytest.raises(PublicError):
        panel.dispatch("register", item)
    monkeypatch.setattr(DashScopeVoice, "voice_status", lambda *args: "OK")
    info = panel.dispatch("register", item)
    assert "private-voice" not in json.dumps(info)
    view = panel.dispatch("voice", {"persona":"sample"})
    assert view["library"][info["key"]] == "Studio"
    assert "private-voice" not in json.dumps(view)
    save = dict(selected=info["key"], persona="sample", rate=1.0, revision=view["revision"])
    monkeypatch.setattr(DashScopeVoice, "voice_status", lambda *args: "PENDING")
    with pytest.raises(PublicError):
        panel.dispatch("voice", save)
    monkeypatch.setattr(DashScopeVoice, "voice_status", lambda *args: "OK")
    panel.dispatch("voice", save)
    assert load_profile(panel.rt.config, "sample").voice == "private-voice"
    assert not bound_voice(panel.rt.config, "sample")


def test_sample_requires_authorization_and_valid_pcm_and_does_not_bind(panel, monkeypatch):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as stream:
        stream.setparams((1, 2, 24000, 0, "NONE", ""))
        stream.writeframes(bytes(24000*2*8))
    inputs = []
    def create(self, data):
        inputs.append(data)
        return "private-new-id"
    monkeypatch.setattr(DashScopeVoice, "enroll", create)
    entry = dict(name="Studio", sample=base64.b64encode(buf.getvalue()).decode())
    for bad in (entry, dict(entry, authorized="true"), dict(entry, authorized=True, sample="bad")):
        with pytest.raises(PublicError):
            panel.dispatch("enroll", bad)
    assert not inputs
    result = panel.dispatch("enroll", dict(entry, authorized=True))
    assert len(inputs) == 1 and result["key"] and "private-new-id" not in json.dumps(result)
    assert not bound_voice(panel.rt.config, "sample")
    assert not list(panel.rt.config.data_dir.rglob("*.wav"))
