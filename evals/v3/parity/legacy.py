"""Exercise the archived V2 SessionRuntime, including its own tools, persistence and send queue."""

from contextlib import ExitStack
from unittest.mock import patch

from wechat_agent.config import AgentConfig
from wechat_agent.core.session import SessionRuntime
from wechat_agent.core.tools import ToolRegistry
from wechat_agent.storage.db import Database
from wechat_agent.tools import web
from wechat_agent.tools.all import register_all_tools
from wechat_agent.types import InboundEvent, LLMResponse, MediaAttachment, ToolCall

from .fixed import ALLOW, HTML, NOW, STYLE, SUMMARY, Clock, Provider, encode, photo


class Script(Provider):
    def response(self, case, i):
        kind = case.kind
        requests = {
            "tools": ("reminder", {"action": "add", "when": f"每个月{case.day}号", "content": "发月报"}),
            "reports": ("group_report", {"period": "今日"}),
            "links": ("read_url", {"url": case.url}),
        }
        if i == 1 and kind in requests:
            name, params = requests[kind]
            return LLMResponse(tool_calls=(ToolCall("pick", name, params),)), encode({"name": name, "arguments": params})
        if kind == "reports" and i == 2:
            reply = encode(SUMMARY)
        elif kind == "links" and i == 2:
            self.reviewed = True
            reply = encode(ALLOW)
        else:
            reply = case.reply
        if i > {"tools": 2, "reports": 3, "links": 4}.get(kind, 1):
            self.unexpected = True
        return LLMResponse(content=reply), reply


class Session(ExitStack):
    def __init__(self, folder, source):
        super().__init__()
        per = folder / "personas"
        per.mkdir()
        (per / "assistant.md").write_text("---\nname: 助手\n---\n" + STYLE, encoding="utf8")
        cfg = AgentConfig(
            data_dir=folder / "data",
            personas_dir=per,
            skills_dir=source / "skills",
            admin_user_id="owner",
            managed_console=True,
            link_review_topics="中国政治",
            group_cooldown_s=0,
            group_hourly_cap=0,
            output_dedup_window_s=0,
            group_prompt_dedup_window_s=0,
            burst_quiet_s=0,
        )
        reg = ToolRegistry()
        register_all_tools(reg, config=cfg)
        db = Database(cfg.db_path)
        self.callback(db.close)
        self.model = Script()
        self.app = SessionRuntime(config=cfg, db=db, provider=self.model, registry=reg)
        self.app.sync_heartbeat(startup=True, self_nick="助手")
        self.enter_context(patch("wechat_agent.tools.schedule_tools.datetime", Clock))
        self.enter_context(patch.object(web, "_fetch_with_per_hop_ssrf_guard", self.fetch))
        self.image = cfg.media_dir / "red.png"
        self.image.parent.mkdir(exist_ok=True, parents=True)
        self.image.write_bytes(photo())

    def fetch(self, url, *a, **kw):
        if url != self.model.case.url:
            raise ValueError("unknown_page")
        self.fetches += 1
        return url, "text/html", HTML

    def prepare(self, case):
        self.fetches = 0
        self.model.start(case)
        self.scope = "group:" + case.room
        self.app.set_group_enabled(case.room, True, display_name="样例群")
        with self.app.db.transaction() as db:
            db.execute("INSERT INTO member_grants VALUES(?,?,?,?,0)", (self.scope, "alice", "repeat_reminder", "owner"))
            db.executemany(
                "INSERT INTO group_messages(scope_id,event_id,sender_id,sender_name,content,created_at) VALUES(?,?,?,?,?,?)",
                ((self.scope, e, a, n, t, ms / 1000) for e, a, n, t, ms in case.history),
            )
        if case.kind == "media":
            media = (MediaAttachment(kind="image", mime="image/png", local_path=str(self.image)),)
            self.app.handle_event(
                InboundEvent(
                    "pic-" + case.id,
                    case.room,
                    True,
                    "alice",
                    "甲",
                    "[图片]",
                    False,
                    media=media,
                    timestamp=(NOW - 500) / 1000,
                )
            )
        return InboundEvent("q-" + case.id, case.room, True, "alice", "甲", case.prompt, True, timestamp=NOW / 1000)

    def turn(self, request, *, capture=None):
        self.outcome = self.app.handle_event(request)
        parts = []
        for _ in range(8):
            cmd = self.app.poll_next_outbound(0, instance_id="desk")
            if not cmd:
                break
            if cmd["conversationId"] != request.conversation_id:
                raise AssertionError("cross-scope send")
            cid, aid = cmd["id"], cmd["attemptId"]
            if cmd["kind"] == "text":
                valid = bool(cmd["text"])
            else:
                payload = (self.app.config.media_dir / cmd["mediaFile"]).read_bytes()
                valid = payload.startswith(b"\x89PNG")
                if valid and capture:
                    capture(payload)
            sent = (
                valid
                and self.app.begin_outbound(cid, aid, "desk")
                and self.app.ack_outbound(cid, ok=True, attempt_id=aid, instance_id="desk")
            )
            parts.append((cmd["kind"], cmd["text"], sent))
            if not sent:
                break
        return parts

    def check(self, case, parts):
        with self.app.db.read() as db:
            states = [
                r[0] for r in db.execute("SELECT status FROM outbound_commands WHERE conversation_id=?", (case.room,))
            ]
            tasks = [
                tuple(r)
                for r in db.execute(
                    "SELECT content,trigger_at,repeat_spec FROM reminders WHERE scope_id=? AND status='active'",
                    (self.scope,),
                )
            ]
        confirmed = bool(parts) and states == ["sent"] * len(parts)
        return confirmed, {
            "fetch": self.fetches == 1,
            "tools_ok": all(t.ok for t in self.outcome.tool_traces),
            "job": tasks == [("发月报", case.due / 1000, f"monthly:{case.day}")],
        }
