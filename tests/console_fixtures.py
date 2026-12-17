from unittest.mock import Mock

import pytest

from wechat_agent.config import AgentConfig
from wechat_agent.core.session import SessionRuntime
from wechat_agent.core.tools import ToolRegistry
from wechat_agent.storage.db import Database
from wechat_agent.tools.all import register_all_tools


@pytest.fixture
def panel(tmp_path):
    from wechat_agent.console.panel import OnlinePanel
    cfg = AgentConfig(data_dir=tmp_path, dashscope_api_key="private-provider", agent_token="private-gateway",
                      admin_user_id="private-admin", personas_dir=tmp_path / "roles", default_persona="assistant")
    cfg.personas_dir.mkdir()
    for name in ("assistant", "sample"):
        (cfg.personas_dir / (name + ".md")).write_text("---\nname: " + name + "\n---\nprivate-role")
    db = Database(cfg.db_path)
    reg = ToolRegistry()
    register_all_tools(reg, config=cfg)
    runtime = SessionRuntime(config=cfg, db=db, provider=Mock(), registry=reg)
    runtime.sync_heartbeat(startup=False, groups=[dict(id="a@chatroom", name="A", memberCount=42,
                            members=[dict(id="alice", name="Alice")]), dict(id="b@chatroom", name="B")])
    runtime.set_group_enabled("a@chatroom", True)
    runtime.get_or_create_scope(conversation_id="charlie", is_group=False, display_name="Charlie")
    try:
        yield OnlinePanel(runtime)
    finally:
        db.close()
