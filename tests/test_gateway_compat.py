"""HTTP Gateway compatibility tests matching the Windows WeChat `adapter.py` wire contract."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Sequence

import httpx

from wechat_agent.config import AgentConfig
from wechat_agent.core.session import SessionRuntime
from wechat_agent.core.tools import ToolRegistry
from wechat_agent.gateway.http_server import make_http_server
from wechat_agent.storage.db import Database
from wechat_agent.tools.builtin import register_builtin_tools
from wechat_agent.types import LLMResponse


class EchoProvider:
    def chat(
        self,
        *,
        instructions: str,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]] = (),
        timeout_s: float = 40.0,
        session_key: str = "",
    ) -> LLMResponse:
        del instructions, tools, timeout_s, session_key
        last = messages[-1]["content"]
        return LLMResponse(content=f"echo:{last}")


def test_adapter_http_protocol_roundtrip(tmp_path: Path) -> None:
    pdir = tmp_path / "personas"
    pdir.mkdir()
    (pdir / "assistant.txt").write_text("测试", encoding="utf-8")

    cfg = AgentConfig(
        data_dir=tmp_path / "data",
        personas_dir=pdir,
        agent_token="secret-token",
        admin_user_id="wxid_admin",
    )
    db = Database(cfg.db_path)
    reg = ToolRegistry()
    register_builtin_tools(reg, personas_dir=pdir, default_persona="assistant")
    rt = SessionRuntime(config=cfg, db=db, provider=EchoProvider(), registry=reg)

    server = make_http_server(rt, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()

    base = f"http://127.0.0.1:{port}"
    headers = {"Authorization": "Bearer secret-token"}
    try:
        with httpx.Client(timeout=5.0, trust_env=False) as client:
            # 1. /health requires no auth
            h = client.get(f"{base}/health")
            assert h.status_code == 200
            assert h.json()["ok"] is True

            # 2. Unauthorized request rejected
            unauth = client.post(f"{base}/wechat/agent/heartbeat", json={})
            assert unauth.status_code == 401

            # 3. Heartbeat syncs groups & returns enabledGroups
            hb = client.post(
                f"{base}/wechat/agent/heartbeat",
                headers=headers,
                json={
                    "startup": True,
                    "selfNick": "星际派蒙",
                    "groups": [{"id": "10000000001@chatroom", "name": "admin、小张", "memberCount": 3}],
                },
            )
            assert hb.status_code == 200
            assert hb.json()["enabledGroups"] == []

            # 4. Admin enables group via DM /开群
            ev = client.post(
                f"{base}/wechat/agent/events",
                headers=headers,
                json={
                    "eventId": "ev-enable",
                    "conversationId": "wxid_admin",
                    "senderId": "wxid_admin",
                    "senderName": "admin",
                    "text": "/开群 admin、小张",
                },
            )
            assert ev.status_code == 200

            # 5. Long-poll /wechat/agent/next receives the queued outbound reply
            nxt = client.get(f"{base}/wechat/agent/next?wait=3", headers=headers)
            assert nxt.status_code == 200
            cmd = nxt.json()["command"]
            assert cmd is not None
            assert cmd["conversationId"] == "wxid_admin"
            assert "已开启群聊" in cmd["text"]

            # 6. ACK outbound command
            ack = client.post(
                f"{base}/wechat/agent/result",
                headers=headers,
                json={"commandId": cmd["id"], "ok": True},
            )
            assert ack.status_code == 200
            assert ack.json()["ok"] is True

            # 7. Next heartbeat reports the enabled group
            hb2 = client.post(
                f"{base}/wechat/agent/heartbeat",
                headers=headers,
                json={"startup": False, "selfNick": "星际派蒙", "groups": []},
            )
            assert hb2.json()["enabledGroups"] == ["10000000001@chatroom"]

            # 8. Internal /wechat/agent/admin/notify enforces auth & locks recipient to admin_user_id
            unauth_n = client.post(f"{base}/wechat/agent/admin/notify", json={"text": "nope"})
            assert unauth_n.status_code == 401
            ok_n = client.post(
                f"{base}/wechat/agent/admin/notify",
                headers=headers,
                json={"text": "✅ 部署测试通知", "conversationId": "10000000001@chatroom"},
            )
            assert ok_n.status_code == 200 and ok_n.json()["ok"] is True
            nxt_n = client.get(f"{base}/wechat/agent/next?wait=3", headers=headers)
            cmd_n = nxt_n.json()["command"]
            assert cmd_n is not None
            assert cmd_n["conversationId"] == "wxid_admin"  # Spoofed group ID ignored!
            assert "部署测试通知" in cmd_n["text"]

            # 9. Admin evolution draft pull/status/update endpoints require auth and round-trip cleanly
            assert client.get(f"{base}/wechat/agent/admin/evolution/status").status_code == 401
            draft, _ = rt.evolution_store.upsert_draft(
                fingerprint="demo-tz-bug",
                classification="L2_BUG",
                title="修复时区展示",
                summary="返回东八区时间",
                suspected_files=["wechat_agent/tools/core_primitives.py"],
                source_signal_ids=[1],
            )
            st_r = client.get(f"{base}/wechat/agent/admin/evolution/status", headers=headers)
            assert st_r.status_code == 200 and st_r.json()["draftCounts"]["pending_review"] == 1
            dr_r = client.get(f"{base}/wechat/agent/admin/evolution/drafts?status=pending_review", headers=headers)
            assert dr_r.status_code == 200 and dr_r.json()["drafts"][0]["draftId"] == draft.draft_id
            up_r = client.post(
                f"{base}/wechat/agent/admin/evolution/drafts/update",
                headers=headers,
                json={"draftId": draft.draft_id, "status": "approved", "reviewerNote": "LGTM"},
            )
            assert up_r.status_code == 200 and up_r.json()["draft"]["status"] == "approved"

            cr_r = client.post(
                f"{base}/wechat/agent/admin/evolution/drafts/create",
                headers=headers,
                json={
                    "fingerprint": "roadmap-p1-1-split",
                    "classification": "L3_FEATURE",
                    "title": "群聊自然拆句分拍回复",
                    "summary": "长回复按语义拆分为2~3条短气泡",
                    "suspectedFiles": ["wechat_agent/core/session.py"],
                },
            )
            assert cr_r.status_code == 200 and cr_r.json()["created"] is True
            assert cr_r.json()["draft"]["status"] == "pending_review"
            assert cr_r.json()["draft"]["riskTier"] == "tier2"
    finally:
        server.shutdown()
        server.server_close()
        db.close()
