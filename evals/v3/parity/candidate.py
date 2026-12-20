"""Replay through the V3 application, including analysis, scheduling and delivery."""

from contextlib import ExitStack
from hashlib import sha256

from wechat_agent.types import LLMResponse, ToolCall
from wechat_agent.v3 import assets
from wechat_agent.v3.app import Application
from wechat_agent.v3.contracts import Message, Scope
from wechat_agent.v3.providers import NativeRead
from wechat_agent.v3.public_reader import PublicReader

from .fixed import ALLOW, HTML, NOW, STYLE, SUMMARY, Provider, encode, photo


class Script(Provider):
    def response(self, case, i):
        def call(name, args):
            return LLMResponse(tool_calls=(ToolCall("c", name, args),), finish_reason="tool_calls")

        answer = LLMResponse(case.reply)
        replies = {
            "tools": [
                call(
                    "schedule",
                    {"op": "create", "trigger": {"kind": "monthly", "day": case.day}, "text": "发月报"},
                ),
                answer,
            ],
            "reports": [
                call("group_report", {"period": "today", "format": "image"}),
                answer,
                LLMResponse(encode(SUMMARY)),
            ],
            "chat": [answer],
            "media": [answer],
            "links": [call("web_fetch", {"target": "link1"}), LLMResponse(encode(ALLOW)), answer],
        }[case.kind]
        if case.kind == "links" and i == 2:
            self.reviewed = True
        if i > len(replies):
            self.unexpected = True
            raise ValueError("unexpected_call")
        reply = replies[i - 1]
        output = reply.content + "".join(encode(vars(tc)) for tc in reply.tool_calls)
        return reply, output


class Session(ExitStack):
    def __init__(self, folder, source):
        super().__init__()
        web = PublicReader(allow_search=False)
        web.http.get = self.fetch
        self.model = Script()
        self.app = Application(
            folder / "data",
            provider=self.model,
            clock=lambda: NOW,
            merge_ms=0,
            web=web,
            native_read=NativeRead("responses", "fixture", True, actions=True),
        )
        self.callback(self.app.close)
        self.png = photo()

    def fetch(self, url, *, end):
        if url != self.model.case.url:
            raise ValueError("unknown_page")
        self.fetches += 1
        return url, 200, "text/html", HTML.decode()

    def prepare(self, case):
        self.model.start(case)
        self.fetches = 0
        s = self.scope = Scope("account", "group", case.room)
        self.app.configure(s, enabled=True)
        self.app.set_persona(s, name="助手", style=STYLE)
        self.app.set_web(s, enabled=True, llm_review=True)
        self.app.set_media(s, enabled=True)
        self.app.grant(s, "alice", {"schedule.repeat", "history.read", "schedule.report", "media.read", "links.read"})
        self.app.backfill(s, (Message(e, a, t, ms, author=n) for e, a, n, t, ms in case.history))
        if case.kind == "media":
            source = "pic-" + case.id
            self.app.receive(s, Message(source, "alice", "[图片]", NOW - 500, author="甲", kind="image"))
            [token] = self.app.media.tickets(s, source)
            self.app.media.upload(s, token["ticket"], self.png, sha256(self.png).hexdigest())
        return Message("q-" + case.id, "alice", case.prompt, NOW, True, author="甲")

    def turn(self, request, *, capture=None):
        self.run = self.app.receive(self.scope, request)
        executed = self.app.work_one()
        if not self.run or self.run != executed:
            raise AssertionError("wrong_run")
        parts = []
        delivery = self.app.delivery
        for _ in range(8):
            p = delivery.claim(self.scope, "desk")
            if p is None:
                break
            if p.kind == "text":
                valid = bool(p.text)
            else:
                payload = assets.load_image(self.app.store.root, p.asset)
                valid = payload.startswith(b"\x89PNG")
                if valid and capture:
                    capture(payload)
            sent = (
                valid
                and delivery.begin(self.scope, "desk", p.attempt)
                and delivery.receipt(self.scope, "desk", p.attempt, "confirmed") == "confirmed"
            )
            parts.append((p.kind, p.text, sent))
            if not sent:
                break
        return parts

    def check(self, case, parts):
        info = self.app.status(self.scope, "alice", self.run)
        tasks = self.app.jobs(self.scope, "alice")
        job = (
            len(tasks) == 1
            and tasks[0].text == "发月报"
            and tasks[0].next_at == case.due
            and tasks[0].rule["kind"] == "monthly"
            and tasks[0].rule["day"] == case.day
        )
        return bool(parts) and info["delivery"] == ["confirmed"] * len(parts), {
            "job": job,
            "fetch": self.fetches == 1,
            "tools_ok": info["state"] == "committed",
        }
