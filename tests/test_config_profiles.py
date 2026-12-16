"""Runtime configuration does not mutate environment or leak one instance into another."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields
import os

import pytest

from wechat_agent.config import AgentConfig


def test_concurrent_config_loads_are_independent_and_do_not_export_values(tmp_path, monkeypatch):
    for name in ("WECHAT_AGENT_TOKEN", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "TAVILY_API_KEY",
                 "AGENT_PROVIDER", "AGENT_DEFAULT_PERSONA"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENT_MAX_TOOL_CALLS", "10")
    files = [tmp_path / ("test-" + name) for name in ("a", "b")]
    for key, file in zip(("a", "b"), files):
        file.write_text(f'WECHAT_AGENT_TOKEN="test-{key}"\nDEEPSEEK_API_KEY=private-{key}\n'
                        f'AGENT_MAX_TOOL_CALLS=3\nAGENT_DEFAULT_PERSONA=role-{key}\n'
                        f'TAVILY_API_KEY=search-{key}\nOPENAI_API_KEY=private-{key}\n')
    before = dict(os.environ)
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(AgentConfig.from_env, files * 10))
    assert dict(os.environ) == before
    for key, cfg in zip(("a", "b") * 10, results):
        assert cfg.agent_token == "test-" + key and cfg.default_persona == "role-" + key
        assert cfg.openai_api_key == cfg.deepseek_api_key == "private-" + key
        assert cfg.tavily_api_key == "search-" + key and cfg.max_tool_calls == 10
        assert cfg.public_settings()["max_tool_calls"] == {"value": 10, "source": "environment"}
        assert cfg.public_settings()["default_persona"]["source"] == "file"
        for value in ("test-" + key, "private-" + key, "search-" + key):
            assert value not in repr(cfg) + str(cfg.public_settings())


def test_named_defaults_and_validation(monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "unrelated")
    monkeypatch.setenv("AGENT_MAX_MODEL_TURNS", "999")
    service = AgentConfig.from_mapping({})
    embedded = AgentConfig()
    assert service == AgentConfig.service_defaults()
    assert service.max_model_turns == 8 and service.heartflow_mode == "soft"
    assert embedded.max_model_turns == 4 and embedded.heartflow_mode == "legacy"
    assert {f.name for f in fields(service) if f.compare and getattr(service, f.name) != getattr(embedded, f.name)} == {
        "max_model_turns", "max_tool_calls", "history_max_turns", "history_max_chars", "in_dialog_window_s",
        "proactive_cooldown_s", "ambient_probe_every_n", "auto_image_caption", "diagnosis_interval_s",
        "consolidation_interval_s", "heartflow_mode", "link_merge_forward", "auto_url_async",
    }
    assert not service.tavily_api_key
    cfg = AgentConfig.from_mapping({
        "AGENT_PROVIDER": "OPENAI_COMPAT", "AGENT_TRACE_ENABLED": "no", "AGENT_OPTIONAL_SKILLS": " a, b ",
        "AGENT_MAX_VIDEO_MB": "300", "AGENT_VIDEO_TARGET_MB": "-1", "VOICE_MAX_DURATION": "57",
        "AGENT_IMAGE_BATCH": "false", "AGENT_DATA_DIR": "~/local", "AGENT_AUTO_URL_ASYNC": "1",
        "AGENT_HEARTFLOW_MODE": "bad", "AGENT_HEARTFLOW_VIEW_FLOOR": "2",
        "AGENT_FORWARD_STAGING_CHAT": "hidden-target", "SANDBOX_BAY_TOKEN": "hidden-token",
        "AGENT_GROUP_BUDGETS": "hidden-groups", "WECHAT_ADMIN_ID": "hidden-owner",
    })
    assert cfg.provider == "openai_compat" and not cfg.trace_enabled
    assert cfg.optional_skills == ("a", "b") and cfg.data_dir.is_absolute()
    assert cfg.max_video_mb == 200 and cfg.video_target_mb == 0 and cfg.voice_max_duration == 30
    assert cfg.auto_url_async and not cfg.image_batch_enabled
    assert cfg.heartflow_mode == "soft" and cfg.heartflow_view_floor == 1
    assert "hidden-" not in repr(cfg) + str(cfg.public_settings())


@pytest.mark.parametrize("name,value", [
    ("AGENT_TURN_TIMEOUT_S", "nan"), ("AGENT_VIDEO_MAX_DURATION_S", "private-token"),
    ("AGENT_HEARTFLOW_TALK_VALUE", "inf"), ("AGENT_PORT", "99999"),
])
def test_malformed_settings_identify_the_key_without_value(name, value):
    with pytest.raises(ValueError) as err:
        AgentConfig.from_mapping({name: value})
    assert name in str(err.value) and value not in str(err.value)


def test_tool_calls_use_their_own_configuration(monkeypatch, tmp_path):
    import httpx
    import json
    from dataclasses import replace
    from test_web_search_failure import _make_ctx, _install_transport, TAVILY_JSON, DDG_HTML
    from wechat_agent.tools import web, analytics

    monkeypatch.setenv("TAVILY_API_KEY", "other-instance")
    paths = [tmp_path / name for name in ("configured", "environment")]
    for path in paths:
        path.touch()
    monkeypatch.setenv("WORDCLOUD_FONT_PATH", str(paths[1]))
    monkeypatch.setattr(analytics, "CJK_FONT_CANDIDATES", ())
    requests = []

    def handler(req):
        requests.append((req.url.host, json.loads(req.content)["api_key"] if req.url.host == "api.tavily.com" else None))
        if req.url.host == "api.tavily.com":
            return httpx.Response(200, json=TAVILY_JSON)
        return httpx.Response(200, text=DDG_HTML)

    _install_transport(monkeypatch, handler)
    ctx = _make_ctx(tmp_path)
    try:
        for values in ({"TAVILY_API_KEY": "configured", "WORDCLOUD_FONT_PATH": str(paths[0])}, {}):
            cfg = AgentConfig.from_mapping(values)
            assert analytics.find_cjk_font(cfg.wordcloud_font_path) == values.get("WORDCLOUD_FONT_PATH")
            assert web._h_web_search(replace(ctx, config=cfg), {"query": "query"}).ok
        assert requests == [("api.tavily.com", "configured"), ("html.duckduckgo.com", None)]
    finally:
        ctx.db.close()


def test_console_keeps_external_admin_and_uses_selected_key(monkeypatch, tmp_path):
    from scripts import local_console as ui

    monkeypatch.setattr(ui, "ROOT", tmp_path)
    monkeypatch.setattr(ui, "DATA", tmp_path / "panel")
    monkeypatch.setattr(ui, "EXTERNAL_ADMIN", False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("WECHAT_ADMIN_ID", "external")
    (tmp_path / ".env").write_text("DEEPSEEK_API_KEY=original\nWECHAT_ADMIN_ID=owner\n")
    base, settings = ui.options()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "other-instance")
    assert os.environ["WECHAT_ADMIN_ID"] == base.admin_user_id == "external"
    assert ui.configured(base, settings).openai_api_key == "original"
