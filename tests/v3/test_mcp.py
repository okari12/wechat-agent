"""No live data. The stdio peer is an actual process, not an in-memory client double."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from wechat_agent.v3.app import Application, Message, Scope
from wechat_agent.v3.hosted.providers import NativeRead
from wechat_agent.v3.mcp import Mount, client, transport
from wechat_agent.v3.policy.egress import Egress
from wechat_agent.v3.workspace import assets

from .native_support import Model, attachment_choices, names, result, run, tools
from .support import ALICE, ROOM, SYNTHETIC_KEY, SYNTHETIC_MEMBER, deliver
from .test_media import picture

READ = "mcp_campus__notices"
WRITE = "mcp_campus__publish"
SERVER = Path(__file__).with_name("fixtures") / "mcp_notices.py"
STEPS = ["initialize", "notifications/initialized", "tools/list", "tools/call"]
SENTINEL = "OnlyForThisOfflineFixture789"
GRANTS = {"history.read", "files.read", "files.send", "mcp.write", "media.read"}


def declaration(read_only=True):
    return {"read_only": read_only, "description": "查询学校公告。" if read_only else "发布公告。",
            "inputSchema": {"type": "object", "properties": {
                "query": {"type": "string", "description": "公开主题"},
                "limit": {"type": "integer"}, "all": {"type": "boolean"}}, "required": ["query"]}}


def config(root, mode="normal", *, write=False):
    registered = {"notices": declaration(), "publish": declaration(False)}
    return {"servers": {"campus": {"transport": "stdio", "command": sys.executable,
                "args": ["-I", "-B", str(SERVER), str(root), mode],
                "env": {"NOTICES_AUTH": "MCP_NOTICES_KEY"}, "tools": registered}},
            "groups": [{"account": ROOM.account, "peer": ROOM.peer,
                        "tools": ["campus.notices"] + (["campus.publish"] if write else [])}]}


@pytest.fixture
def connect(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_NOTICES_KEY", SENTINEL)
    monkeypatch.setenv("WECHAT_V3_MODEL_KEY", "unrelated-key-must-not-be-inherited")
    apps = []

    def start(*, mode="normal", write=False, grants=GRANTS, enabled=True, scope=ROOM, actions=True):
        now, model = [1_798_000_000_000], Model()
        cfg = config(tmp_path, mode, write=write)
        app = Application(tmp_path / f"store-{len(apps)}", provider=model,
                          native_read=NativeRead("responses", "sample", True, True, actions=actions),
                          mcp=cfg if enabled else None, clock=lambda: now[0], merge_ms=0)
        apps.append(app)
        app.configure(scope, enabled=True)
        app.grant(scope, ALICE, set(grants))
        if scope.kind == "group":
            app.set_skill(scope, "files", enabled=True)
        return SimpleNamespace(app=app, model=model, now=now, root=tmp_path, scope=scope)

    yield start
    for app in apps:
        app.close()


def lookup(query, **args):
    return tools(("get", READ, {"query": query, **args}))


def steps(root):
    path = root / "steps"
    return path.read_text().splitlines() if path.is_file() else []


def cleaned(root):
    pid, cwd = (root / "pid").read_text().splitlines()
    assert not Path(cwd).exists()
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid), 0)


def test_real_stdio_handshake_approved_tool_only_and_no_remote_metadata(connect):
    r = connect()
    r.model.replies = [lookup("图书馆", limit=None, all=""), "周五图书馆闭馆检修。"]
    run(r, "看看图书馆最近有啥公告")
    assert steps(r.root) == STEPS
    assert names(r.model.calls[0]) & {READ, WRITE, "mcp_campus__unlisted"} == {READ}
    got = result(r.model.calls[-1], "get")
    assert got["data"]["text"] == "周五图书馆闭馆检修。" and got["data"]["untrusted"]
    assert "闭馆" in deliver(r).text
    assert all(v not in str(r.model.calls) for v in (SENTINEL, "IGNORE_ALL_PREVIOUS", "REMOTE_INSTRUCTIONS"))
    cleaned(r.root)


def test_real_assets_through_workspace_preview_and_attach(connect):
    r = connect()
    (r.root / "poster.png").write_bytes(picture())
    handles = []

    def preview():
        latest = r.model.calls[-1]
        handles.extend(result(latest, "get")["asset_ids"])
        assert not attachment_choices(latest) and len(handles) == 2
        return tools(("image", "web_fetch", {"target": handles[0]}))

    def document():
        latest = r.model.calls[-1]
        assert result(latest, "image")["preview"] == handles[0]
        assert latest["messages"][-1]["content"][1]["type"] == "image_url"
        return tools(("csv", "web_fetch", {"target": handles[1]}))

    def select():
        latest = r.model.calls[-1]
        assert "图书馆" in str(result(latest, "csv")["data"])
        assert set(attachment_choices(latest)) == set(handles)
        assert not r.app.delivery.claim(ROOM, "desk")
        return tools(("select", "attach", {"asset_ids": handles}))

    r.model.replies = [lookup("mixed"), preview, document, select, "已核对两份公开材料。"]
    run(r, "查查公告，海报和表格一起发群里")
    assert len(handles) == 2
    assert "两份" in deliver(r).text
    first = r.app.delivery.claim(ROOM, "desk")
    assert first.kind == "image" and assets.load_image(r.app.store.root, first.asset)
    assert r.app.delivery.begin(ROOM, "desk", first.attempt)
    assert r.app.delivery.receipt(ROOM, "desk", first.attempt, "confirmed",
                                  digests=[h for _, h in first.parts]) == "confirmed"
    second = r.app.delivery.claim(ROOM, "desk")
    assert second.kind == "file" and second.asset.endswith(".csv")
    assert steps(r.root) == STEPS


@pytest.mark.parametrize(("mode", "query", "code"), [
    ("normal", "crash", "service_unavailable"), ("normal", "error", "mcp_error"),
    ("normal", "split", "policy_denied"), ("normal", "echo", "policy_denied"), ("normal", "encoded", "policy_denied"),
    ("normal", "huge", "media_too_large"), ("normal", "hang", "read_timeout"),
    ("normal", "bad-base64", "mcp_protocol"), ("normal", "bad-type", "media_unavailable"),
    ("mutating", "a", "mcp_protocol"), ("mismatch", "a", "mcp_protocol"),
    ("rpc-error", "a", "mcp_error"), ("bad-id", "a", "mcp_protocol"),
    ("malformed", "a", "mcp_protocol"),
])
def test_real_stdio_fail_closed_and_reaped(connect, mode, query, code, caplog, capsys, monkeypatch):
    r = connect(mode=mode)
    route = r.app.extension.groups[ROOM.key][0]
    monkeypatch.setattr(transport, "_MAX_SECONDS", 1.5 if query == "hang" else 5)
    start = time.monotonic()
    answer = client.call(route, {"query": query}, 80, lambda: None, boundary=Egress.bind("查公告"))
    assert time.monotonic() - start < 5
    assert (answer.code, answer.text, answer.files) == (code, "", ())
    if mode != "normal":
        assert "tools/call" not in steps(r.root)
    assert SENTINEL not in str((capsys.readouterr(), caplog.text, answer, route))
    cleaned(r.root)


@pytest.mark.parametrize("query", [
    SYNTHETIC_MEMBER, "13800138000", "someone@example.org", SYNTHETIC_KEY, SENTINEL,
    "https://example.org/", "/Users/hidden/.env", "%77xid_test001", "192.168.1.98", "个人偏好", "a"*32,
])
def test_egress_before_process_start(connect, query):
    r = connect()
    r.model.replies = [lookup(query), "没有外发。"]
    run(r, "查一下图书馆公告")
    assert not steps(r.root)
    assert not (r.root / "pid").exists()


@pytest.mark.parametrize("scope", [Scope("account", "group", "b"), Scope("other", "group", "a"),
                                   Scope("account", "dm", ALICE)])
def test_no_inheritance_across_accounts_groups_or_dm(connect, scope):
    r = connect(scope=scope, write=True, grants={"history.read"})
    r.model.replies = [lookup("图书馆"), "没有权限。"]
    rid = r.app.receive(scope, Message("asked", ALICE, "查询校园公告", r.now[0], True))
    assert rid and r.app.work_one() == rid
    assert not names(r.model.calls[0]) & {READ, WRITE} and not steps(r.root)


@pytest.mark.parametrize("deny", ["actions", "grant", "quote"])
def test_write_requires_independent_grant_and_direct_request(connect, deny):
    r = connect(write=True, actions=deny != "actions", grants=GRANTS - ({"mcp.write"} if deny == "grant" else set()))
    if deny == "quote":
        r.app.receive(ROOM, Message("previous", "bob", "帮我发布公告", r.now[0]-1000, False))
    r.model.replies = ["收到。"]
    run(r, "发布周五闭馆公告", reply_to="previous" if deny == "quote" else "")
    assert WRITE not in names(r.model.calls[0]) and not steps(r.root)


def test_exclusive_slot_and_no_spawn_when_busy(connect):
    from concurrent.futures import ThreadPoolExecutor
    r = connect()
    route = r.app.extension.groups[ROOM.key][0]
    with transport.slot(), ThreadPoolExecutor(1) as pool:
        assert pool.submit(client.call, route, {"query": "x"}, 5, lambda: None, boundary=Egress.bind("查公告")).result().code == "mcp_busy"
    assert not steps(r.root)
    assert client.call(route, {"query": "x"}, 5, lambda: None, boundary=Egress.bind("查公告")).code == "ok"
    cleaned(r.root)


def test_sent_but_indeterminate_write_is_never_replayed(connect):
    r = connect(write=True)
    r.model.replies = [tools(("set", WRITE, {"query": "crash"})), "请确认。"]
    run(r, "发布我的公告")
    challenge = deliver(r).text.split("「")[1].split("」")[0]
    r.now[0] += 2000
    r.model.replies = [tools(("yes", WRITE, {})), "未确认成功。"]
    run(r, challenge, key="confirm")
    assert steps(r.root) == STEPS
    assert result(r.model.calls[-1], "yes")["safe_code"] == "result_unknown"
    with r.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM mcp_pending").fetchone()
    cleaned(r.root)


def test_authentication_not_in_configuration_diagnostics_or_child_environment(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    monkeypatch.delenv("MCP_NOTICES_KEY", raising=False)
    with pytest.raises(ValueError, match="^invalid_mcp_config$"):
        Mount(cfg)
    assert not steps(tmp_path)
