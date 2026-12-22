"""Synthetic provider, network and clock for native V3 integration tests."""

import json
from types import SimpleNamespace

from wechat_agent.types import LLMResponse, ToolCall
from wechat_agent.v3.app import Application, Message
from wechat_agent.v3.hosted.providers import NativeRead
from wechat_agent.v3.web.reader import Page

from .support import ALICE, ROOM, deliver


def tools(*calls, content="不要发送的草稿", continuation=()):
    def native(name, args):
        # Service fixtures use Job.action. Native calls exercise the published schedule.op schema.
        if name == "schedule" and isinstance(args, dict) and "action" in args and "op" not in args:
            args = args.copy()
            args["op"] = args.pop("action")
            if "period" in args:
                args["report"] = {k: args.pop(k) for k in ("period", "format") if k in args}
        return args

    return LLMResponse(
        content, tuple(ToolCall(key, name, native(name, data)) for key, name, data in calls), "tool_calls", 33, 12, continuation=continuation
    )


def names(call):
    return {t["function"]["name"] for t in call["tools"]}


def readonly_followup(r, rid):
    """An implicit continuation is an ordinary read, never another write permit."""
    r.model.replies = ["知道了。"]
    assert rid and r.app.work_one() == rid
    assert not names(r.model.calls[-1]) & {"schedule", "memory"}
    assert deliver(r).text == "知道了。"


def attachment_choices(call):
    """Only an issued handle listed here can actually be selected."""
    return next((t["function"]["parameters"]["properties"]["asset_ids"]["items"].get("enum", [])
                 for t in call["tools"] if t["function"]["name"] == "attach"), [])


def attachment_limit(call):
    """An empty asset list still allows addressing, never selecting an unoffered file."""
    return next((t["function"]["parameters"]["properties"]["asset_ids"]["maxItems"]
                 for t in call["tools"] if t["function"]["name"] == "attach"), 0)


def last_tool(r):
    """Inspect what the model actually learned, independent of its final wording."""
    messages = r.model.calls[-1]["messages"]
    return json.loads(next(m["content"] for m in reversed(messages) if m.get("role") == "tool"))


def result(call, key):
    return json.loads(next(m["content"] for m in call["messages"] if m.get("tool_call_id") == key))


class Model:
    model = "sample"
    supports_vision = True

    def __init__(self):
        self.calls = []
        self.replies = []

    def chat(self, **kw):
        self.calls.append(kw)
        value = self.replies.pop(0)
        value = value() if callable(value) else value
        return LLMResponse(value, input_tokens=25, output_tokens=7) if isinstance(value, str) else value


class Reader:
    allow_search = True

    def __init__(self):
        self.calls = []
        self.pages = []

    def _one(self, action, query, kw):
        self.calls.append((action, query, kw))
        value = self.pages.pop(0)
        if isinstance(value, Exception):
            raise value
        return value() if callable(value) else value

    def read(self, url, **kw):
        return self._one("read", url, kw)

    def search(self, query, **kw):
        return self._one("search", query, kw)


def build_trial(tmp_path):
    model = Model()
    time = [1_798_000_000_000]
    apps = []
    reader = Reader()
    profile = NativeRead("responses", model.model, True, True)

    def open_app(connection=profile):
        a = Application(
            tmp_path, provider=model, clock=lambda: time[0], merge_ms=0, native_read=connection, web=reader
        )
        apps.append(a)
        return a

    app = open_app()
    app.configure(ROOM, enabled=True)
    app.set_web(ROOM, enabled=True, search=True)
    app.grant(ROOM, ALICE, {"history.read", "links.read", "web.search", "media.read"})
    yield SimpleNamespace(app=app, model=model, now=time, reopen=open_app, web=reader)
    for app in apps:
        app.close()


def receive(r, text="你好", key="request", **kw):
    return r.app.receive(ROOM, Message(key, ALICE, text, r.now[0], True, **kw))


def run(r, text="你好", key="request", **kw):
    rid = receive(r, text, key, **kw)
    assert r.app.work_one() == rid
    return rid


LINK = "https://news.example.org/42?private=token"
ARTICLE = Page("ok", LINK, "行星观察", "周五能看到行星。")
WALL = Page("login_required", LINK, "验证提示", "登录后可见才可继续阅读")
FETCH = tools(("read", "web_fetch", {"target": "link1"}))
SEARCH = tools(("find", "web_search", {"query": "行星 北京"}))
READ_OR_SEARCH = f"读一下 {LINK} ，打不开可以公开搜索 北京 行星 观察"
