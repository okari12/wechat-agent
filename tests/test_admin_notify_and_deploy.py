"""Tests for M1 self-evolution foundation: admin notifications and privacy scanner."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any, Sequence

from wechat_agent.config import AgentConfig
from wechat_agent.core.session import SessionRuntime
from wechat_agent.core.tools import ToolRegistry
from wechat_agent.storage.db import Database
from wechat_agent.tools.all import register_all_tools
from wechat_agent.types import LLMResponse


class _NoopProvider:
    def chat(
        self,
        *,
        instructions: str,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]] = (),
        timeout_s: float = 40.0,
        session_key: str = "",
    ) -> LLMResponse:
        return LLMResponse(content="ok")


def _load_privacy_module():
    script_path = Path(__file__).resolve().parent.parent / "scripts" / "privacy_check.py"
    spec = importlib.util.spec_from_file_location("privacy_check", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_runtime(tmp_path: Path, *, admin_user_id: str = "wxid_admin") -> SessionRuntime:
    pdir = tmp_path / "personas"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "assistant.md").write_text("---\nname: 助手\n---\n你是助手。", encoding="utf-8")
    cfg = AgentConfig(
        data_dir=tmp_path / "data",
        personas_dir=pdir,
        admin_user_id=admin_user_id,
    )
    db = Database(cfg.db_path)
    reg = ToolRegistry()
    register_all_tools(reg, config=cfg)
    return SessionRuntime(config=cfg, db=db, provider=_NoopProvider(), registry=reg)


def test_notify_admin_enqueues_strictly_to_admin_dm(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path, admin_user_id="wxid_admin")
    try:
        res = rt.notify_admin("✅ 已自动上线 abc1234")
        assert res["ok"] is True
        assert res["commandId"]
        cmd = rt.poll_next_outbound(wait_seconds=0.1)
        assert cmd is not None
        assert cmd["conversationId"] == "wxid_admin"
        assert cmd["kind"] == "text"
        assert "abc1234" in cmd["text"]

        # Reject empty text
        empty = rt.notify_admin("   ")
        assert empty["ok"] is False and empty["error"] == "empty_text"

        # Truncate overly long text safely
        long_res = rt.notify_admin("x" * 2500)
        assert long_res["ok"] is True
        cmd2 = rt.poll_next_outbound(wait_seconds=0.1)
        assert cmd2 is not None and len(cmd2["text"]) == 2000 and cmd2["text"].endswith("...")
    finally:
        rt.db.close()


def test_notify_admin_refuses_missing_or_group_admin_id(tmp_path: Path) -> None:
    rt_empty = _make_runtime(tmp_path / "a", admin_user_id="")
    try:
        res = rt_empty.notify_admin("hello")
        assert res["ok"] is False
        assert res["error"] == "admin_user_id_not_configured"
    finally:
        rt_empty.db.close()

    rt_grp = _make_runtime(tmp_path / "b", admin_user_id="g1@chatroom")
    try:
        res = rt_grp.notify_admin("hello")
        assert res["ok"] is False
        assert res["error"] == "admin_user_id_not_configured"
    finally:
        rt_grp.db.close()


def test_privacy_scanner_catches_leaks_and_passes_clean_text() -> None:
    mod = _load_privacy_module()

    # Clean technical issue text passes strict mode
    clean = "Fix timezone rendering in search_history: render timestamps in UTC+8 instead of naive UTC."
    assert mod.scan_text(clean, strict_issue_mode=True) == []

    # Secrets and PII are blocked (constructed dynamically so the test file itself stays clean)
    fake_sk = "sk-" + "a" * 28
    fake_ghp = "ghp_" + "b" * 28
    fake_wxid = "wxid_" + "a1b2c3d4e5f6g7"
    fake_room = "99998888777" + "@chatroom"
    fake_ts_ip = "100." + "120.55.88"
    assert mod.scan_text(f"key = {fake_sk}", strict_issue_mode=False)
    assert mod.scan_text(f"token = {fake_ghp}", strict_issue_mode=False)
    assert mod.scan_text(f"user = {fake_wxid}", strict_issue_mode=False)
    assert mod.scan_text(f"group = {fake_room}", strict_issue_mode=False)
    assert mod.scan_text(f"host = {fake_ts_ip}", strict_issue_mode=False)

    # Strict issue mode blocks even synthetic wxid / chatroom strings and runtime nicknames
    assert mod.scan_text("sender wxid_admin reported bug", strict_issue_mode=True)
    assert mod.scan_text("in g1@chatroom today", strict_issue_mode=True)
    assert mod.scan_text(
        "user RealNick complained",
        strict_issue_mode=True,
        extra_forbidden_terms=("RealNick",),
    )

    # Current repository must pass cleanly
    repo_root = Path(__file__).resolve().parent.parent
    assert mod.scan_repo(repo_root) == []
