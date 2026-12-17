import base64
import json
import os
from dataclasses import replace

import pytest

from console_fixtures import panel
from wechat_agent.console.server import Conflict, PublicError
from wechat_agent.core.voice_bindings import bind_voice, bound_voice
from wechat_agent.providers.dashscope_voice import DashScopeVoice
from wechat_agent.types import LLMResponse


def role(panel, scene="group", name="sample", **values):
    return panel.dispatch("persona", dict(persona=name, scene=scene, **values))


def test_prompt_is_scene_local_atomic_and_survives_restart(panel):
    rt = panel.rt
    base = rt.config.personas_dir / "sample.md"
    before = base.read_bytes()
    group = role(panel)
    assert group["prompt"] == "private-role" and not group["custom"]
    assert "private-role" not in json.dumps(panel.dispatch("load", {}))
    after = role(panel, prompt="Group words", revision=group["revision"])
    assert after["custom"] and after["prompt"] == "Group words" and after == role(panel)
    assert role(panel, "dm")["prompt"] == "private-role"
    assert rt.context_builder._persona_body("sample", "group") == "Group words"
    assert rt.context_builder._persona_body("assistant", "group") == "private-role"
    assert base.read_bytes() == before
    with pytest.raises(Conflict):
        role(panel, prompt="overwrite", revision=group["revision"])
    with pytest.raises(Conflict):
        role(panel, "dm", prompt="swap", revision=after["revision"])
    with pytest.raises(PublicError):
        role(panel, prompt=" ", revision=after["revision"])
    assert role(panel, reset=True, revision=after["revision"]) == group


@pytest.mark.parametrize("name,scene", [("../sample","group"),("sample","../../"),("unknown","dm"),("sample","")])
def test_persona_target_is_an_installed_role_and_one_scene(panel, name, scene):
    with pytest.raises(PublicError):
        role(panel, scene=scene, name=name)


def test_no_prompt_through_symlink(panel):
    if os.name == "nt":
        pytest.skip("Linux host policy")
    root = panel.rt.config.data_dir / "persona_prompts"
    root.mkdir()
    outside = panel.rt.config.data_dir / "do-not-use"
    outside.write_text("private-external")
    (root / "sample.dm.txt").symlink_to(outside)
    with pytest.raises(PublicError):
        role(panel, "dm")
    assert outside.read_text() == "private-external"


def test_voice_preview_uses_actual_profile_and_keeps_binding_private(panel, monkeypatch):
    cfg = panel.rt.config
    bind_voice(cfg, "sample", "private-testvoice")
    calls = []
    def speak(self, text, voice, *args, **kw):
        calls.append((voice, self.billing is panel.rt.billing))
        self.used_voice = voice
        return b"test-audio"
    monkeypatch.setattr(DashScopeVoice, "synthesize", speak)
    roles = panel.dispatch("load", {})["people"]
    assert roles["sample"]["bound"]
    result = panel.dispatch("preview", dict(persona="sample", emotion="happy"))
    assert base64.b64decode(result["wav"]) == b"test-audio"
    assert calls == [("private-testvoice", True)]
    assert "private-testvoice" not in json.dumps([roles, result])
    assert bound_voice(cfg, "sample") == "private-testvoice"


def test_simulation_uses_live_prompt_with_isolated_tools_and_no_gateway(panel, monkeypatch):
    from wechat_agent.providers.openai_compat import OpenAICompatProvider
    from wechat_agent.gateway import http_server
    rt = panel.rt
    rt.config = replace(rt.config, provider="openai_compat", openai_api_key="dummy")
    def forbid(*args, **kwargs):
        raise AssertionError("real gateway must never run")
    calls = []
    monkeypatch.setattr(http_server, "make_http_server", forbid)
    def mock(self, *args, **kwargs):
        calls.append(str(args) + str(kwargs))
        return LLMResponse(content="Test reply")
    monkeypatch.setattr(OpenAICompatProvider, "chat", mock)
    role(panel, "dm", prompt="DM VOICE ONLY", revision=role(panel, "dm")["revision"])
    reply = panel.dispatch("simulate", dict(persona="sample", text="你好", group=False))
    assert reply["text"] == "Test reply" and "DM VOICE ONLY" in calls[0]
    assert "关闭" in panel.dispatch("simulate", dict(persona="sample", text="/关群", group=True, admin=True))["text"]
    assert rt.is_group_enabled("a@chatroom")
    with rt.db.read() as c:
        for table in ("outbound_commands","turns","inbound_events","inbox_tasks"):
            assert not c.execute("SELECT 1 FROM " + table).fetchone()
        assert c.execute("SELECT count(*) FROM scopes").fetchone()[0] == 3
    assert not list(rt.config.data_dir.glob("simulation-*"))
