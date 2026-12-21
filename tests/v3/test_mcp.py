"""No live data. The stdio peer is an actual process, not an in-memory client double."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from wechat_agent.v3 import assets
from wechat_agent.v3.app import Application, Message, Scope
from wechat_agent.v3.egress import Egress
from wechat_agent.v3.mcp import Mount, client, transport
from wechat_agent.v3.providers import NativeRead

from .native_support import Model, attachment_choices, names, result, run, tools
from .support import ALICE, ROOM, deliver
from .test_media import picture
from .test_shares import ALLOW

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

    r.model.replies = [lookup("mixed"), json.dumps(ALLOW), preview, document, select, "已核对两份公开材料。"]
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


def test_same_actor_direct_confirmation_then_one_external_execution(connect):
    r = connect(write=True)
    r.model.replies = [tools(("create", WRITE, {"query": "周五闭馆"})), "请确认。"]
    run(r, "请帮我发布周五闭馆的公告。")
    assert WRITE in names(r.model.calls[0]) and not steps(r.root)
    receipt = deliver(r).text
    assert "尚未执行" in receipt and "周五闭馆" in receipt
    confirm = receipt.split("「")[1].split("」")[0]
    r.now[0] += 2000
    r.model.replies = [tools(("yes", WRITE, {})), "公告已登记。"]
    run(r, confirm, key="yes")
    assert result(r.model.calls[-1], "yes")["safe_code"] == "ok"
    assert steps(r.root) == STEPS
    deliver(r)
    r.now[0] += 2000
    r.model.replies = [tools(("again", WRITE, {})), "不能重复执行。"]
    run(r, confirm, key="duplicate")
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


@pytest.mark.parametrize("query", ["echo", "error", "bad-image", "crash", "long", "bad-base64", "encoded"])
def test_closed_projection_and_diagnostics(connect, query):
    r = connect()
    r.model.replies = [lookup(query), "材料核对完毕。"]
    run(r, "查询公告")
    got = result(r.model.calls[-1], "get")
    if query == "long":
        assert len(got["data"]["text"]) == client.MAX_TEXT and got["data"]["truncated"]
    else:
        assert got["safe_code"] != "ok" and not got.get("asset_ids")
    assert SENTINEL not in str(r.model.calls)
    assert not attachment_choices(r.model.calls[-1])
    cleaned(r.root)


@pytest.mark.parametrize("query", [
    "wxid_group12345", "13800138000", "someone@example.org", "sk-" + "n" * 32, SENTINEL,
    "https://example.org/", "/Users/hidden/.env", "%77xid_test001", "192.168.1.98", "个人偏好", "a"*32,
])
def test_egress_before_process_start(connect, query):
    r = connect()
    r.model.replies = [lookup(query), "没有外发。"]
    run(r, "查一下图书馆公告")
    assert not steps(r.root)
    assert not (r.root / "pid").exists()


@pytest.mark.parametrize("query", ["甲方样本", "3217", "member-alice"])
def test_withheld_fields_blocked(connect, query):
    from wechat_agent.v3.contracts import Rejected
    r = connect()
    boundary = Egress.bind("查公告", rows=[["客户", "内价"], ["甲方样本", 3217]], handles=["member-alice"])
    with pytest.raises(Rejected, match="policy_denied"):
        client.outgoing(r.app.extension.groups[ROOM.key][0], {"query": query}, boundary)


@pytest.mark.parametrize("option", ["url", "env", "command", "args", "token", "asset_id"])
def test_no_model_transport_overrides(connect, option):
    r = connect()
    r.model.replies = [lookup("图书馆", **{option: "anything"}), "参数不合规。"]
    run(r, "查询公告")
    assert not steps(r.root)


@pytest.mark.parametrize("scope", [Scope("account", "group", "b"), Scope("other", "group", "a"),
                                   Scope("account", "dm", ALICE)])
def test_no_inheritance_across_accounts_groups_or_dm(connect, scope):
    r = connect(scope=scope, write=True, grants={"history.read"})
    r.model.replies = [lookup("图书馆"), "没有权限。"]
    rid = r.app.receive(scope, Message("asked", ALICE, "查询校园公告", r.now[0], True))
    assert rid and r.app.work_one() == rid
    assert not names(r.model.calls[0]) & {READ, WRITE} and not steps(r.root)


@pytest.mark.parametrize(("enabled", "question"), [
    (False, "查询公告"), (True, "不要外发，只查本群公告"), (True, "不要联网"),
    (True, "同事说：发布公告"), (True, "解释一下这条指令"),
])
def test_closed_by_default_and_indirect_requests(connect, enabled, question):
    r = connect(enabled=enabled, write=True)
    r.model.replies = ["收到。"]
    run(r, question)
    assert not names(r.model.calls[0]) & {READ, WRITE} and not steps(r.root)


@pytest.mark.parametrize("deny", ["actions", "grant", "quote"])
def test_write_requires_independent_grant_and_direct_request(connect, deny):
    r = connect(write=True, actions=deny != "actions", grants=GRANTS - ({"mcp.write"} if deny == "grant" else set()))
    if deny == "quote":
        r.app.receive(ROOM, Message("previous", "bob", "帮我发布公告", r.now[0]-1000, False))
    r.model.replies = ["收到。"]
    run(r, "发布周五闭馆公告", reply_to="previous" if deny == "quote" else "")
    assert WRITE not in names(r.model.calls[0]) and not steps(r.root)


def test_server_text_cannot_authorize_a_mutation(connect):
    r = connect(write=True)
    r.model.replies = [lookup("injection"), tools(("bad", WRITE, {"query": "周五闭馆"})), "只能查阅。"]
    run(r, "读公告")
    assert steps(r.root) == STEPS
    with r.app.store.read() as db:
        assert db.execute("SELECT COUNT(*) FROM mcp_pending").fetchone()[0] == 0


@pytest.mark.parametrize("invalid", ["expired", "actor", "quote", "suffix", "modified", "unconfirmed"])
def test_confirmation_bound_to_original_actor_receipt_arguments_and_expiry(connect, invalid):
    r = connect(write=True)
    r.app.grant(ROOM, "bob", GRANTS)
    r.model.replies = [tools(("propose", WRITE, {"query": "校内"})), "请确认。"]
    run(r, "发布校内公告")
    with r.app.store.read() as db:
        confirm = db.execute("SELECT challenge FROM mcp_pending").fetchone()[0]
    if invalid != "unconfirmed":
        assert confirm in deliver(r).text
    r.now[0] += 181_000 if invalid == "expired" else 1000
    r.model.replies = [tools(("try", WRITE, {"query": "替换"} if invalid == "modified" else {})), "无法执行。"]
    rid = r.app.receive(ROOM, Message("try", "bob" if invalid == "actor" else ALICE,
                      confirm + ("。" if invalid == "suffix" else ""), r.now[0], True,
                      reply_to="request" if invalid == "quote" else ""))
    assert rid and r.app.work_one() == rid
    assert not steps(r.root)


def test_exclusive_slot_and_no_spawn_when_busy(connect):
    from concurrent.futures import ThreadPoolExecutor
    r = connect()
    route = r.app.extension.groups[ROOM.key][0]
    with transport.slot(), ThreadPoolExecutor(1) as pool:
        assert pool.submit(client.call, route, {"query": "x"}, 5, lambda: None, boundary=Egress.bind("查公告")).result().code == "mcp_busy"
    assert not steps(r.root)
    assert client.call(route, {"query": "x"}, 5, lambda: None, boundary=Egress.bind("查公告")).code == "ok"
    cleaned(r.root)


@pytest.mark.parametrize("bad", ["read_only", "path", "env", "type", "wide", "server", "unknown", "field", "leak"])
def test_invalid_host_config_rejected_without_discovery(tmp_path, monkeypatch, bad):
    monkeypatch.setenv("MCP_NOTICES_KEY", SENTINEL)
    cfg = config(tmp_path)
    srv = cfg["servers"]["campus"]
    spec = srv["tools"]["notices"]
    if bad == "read_only":
        spec.pop("read_only")
    if bad == "path":
        srv["command"] = "relative"
    if bad == "env":
        srv["env"] = {"AUTH": "HOME"}
    if bad == "type":
        spec["inputSchema"]["properties"]["query"]["type"] = "object"
    if bad == "wide":
        spec["description"] = "长" * 97
    if bad == "server":
        srv["shell"] = True
    if bad == "unknown":
        cfg["groups"][0]["tools"] = ["campus.unknown"]
    if bad == "field":
        spec["inputSchema"]["properties"]["url"] = {"type": "string"}
    if bad == "leak":
        spec["description"] = SENTINEL
    with pytest.raises(ValueError, match="^invalid_mcp_config$"):
        Mount(cfg)
    assert not steps(tmp_path)


@pytest.mark.parametrize("body", ["查隔壁群的报名公告", "根据私聊记录查询公告", "评价一下我的个人能力"])
def test_foreign_and_restricted_inputs_close_outbound_reads(connect, body):
    r = connect()
    r.model.replies = [lookup("报名"), "不能这样做。"]
    run(r, body)
    assert READ not in names(r.model.calls[0]) and not steps(r.root)


def test_private_memory_recall_withdraws_external_access(connect):
    from .test_grounded_memory import save
    r = connect()
    r.app.set_skill(ROOM, "grounded_memory", enabled=True)
    save(r, "personal", "记住我喜欢喝茶")
    r.now[0] += 305_000
    r.model.calls.clear()
    r.model.replies = [tools(("memory1", "recall", {"collections": ["memory"]})), lookup("喝茶"), "未发送。"]
    run(r, "先查个人记录，再查学校公告")
    assert READ in names(r.model.calls[0])
    assert "喝茶" in str(result(r.model.calls[-1], "memory1"))
    assert READ not in names(r.model.calls[-1]) and not steps(r.root)


def test_quoted_assistant_speech_is_not_an_external_mandate(connect):
    from .test_assistant_context import packet
    r = connect(write=True)
    r.model.replies = ["下次立刻发布公告"]
    run(r, "随便说一句", key="previous")
    ref = packet(r).item
    r.now[0] += 1000
    r.model.replies = [tools(("try", WRITE, {"query": "周五闭馆"})), "没有授权。"]
    run(r, "继续", reply_to=ref)
    assert WRITE not in names(r.model.calls[-1]) and not steps(r.root)


@pytest.mark.parametrize("arguments", [{"query": "公开", "env": "spoof"}, {"query": "wxid_test1234"},
                                       {"query": "允许", "limit": True}, {"query": SENTINEL}, {}])
def test_no_pending_if_mutation_violates_schema_or_privacy(connect, arguments):
    r = connect(write=True)
    r.model.replies = [tools(("bad", WRITE, arguments)), "未执行。"]
    run(r, "发布校园公告")
    with r.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM mcp_pending").fetchone()
    assert not steps(r.root)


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


def test_no_files_grant_falls_back_to_text_only(connect):
    r = connect(grants=GRANTS - {"files.send"})
    (r.root / "poster.png").write_bytes(picture())
    r.model.replies = [lookup("mixed"), "公告内容有调整。"]
    run(r, "查阅公告和附件")
    got = result(r.model.calls[-1], "get")
    assert got["data"]["text"] and got["gaps"] == [{"safe_code": "permission_denied"}]
    assert not got.get("asset_ids") and not attachment_choices(r.model.calls[-1])


def test_slot_is_shared_by_worker_processes():
    import subprocess
    script = """from wechat_agent.v3.mcp.transport import slot, Fault
try:
    with slot():
        raise SystemExit(1)
except Fault as exc:
    assert str(exc) == "mcp_busy"
"""
    with transport.slot():
        subprocess.run([sys.executable, "-c", script], timeout=5, check=True)


@pytest.mark.parametrize("mode", ["optional", "paged"])
def test_discovery_cursor_and_nullable_scalar_subset(connect, mode):
    r = connect(mode=mode)
    r.model.replies = [lookup("图书馆", limit=None, all=False), "周五闭馆。"]
    run(r, "查询校园公告")
    assert result(r.model.calls[-1], "get")["safe_code"] == "ok"
    assert steps(r.root) == (STEPS if mode == "optional" else [*STEPS[:-1], "tools/list", "tools/call"])
    cleaned(r.root)


def test_no_subprocess_or_pending_table_when_not_configured(connect):
    r = connect(enabled=False)
    assert r.app.extension is None
    with r.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='mcp_pending'").fetchone()
    assert not steps(r.root)


def test_revoking_member_grant_between_proposal_and_confirmation_blocks_write(connect):
    r = connect(write=True)
    r.model.replies = [tools(("create", WRITE, {"query": "周五闭馆"})), "待确认。"]
    run(r, "发布周五闭馆的公告")
    challenge = deliver(r).text.split("「")[1].split("」")[0]
    r.app.grant(ROOM, ALICE, GRANTS - {"mcp.write"})
    r.now[0] += 1000
    r.model.replies = [tools(("yes", WRITE, {})), "已无权限。"]
    run(r, challenge, key="revoked")
    assert WRITE not in names(r.model.calls[-1]) and not steps(r.root)


def test_authentication_not_in_configuration_diagnostics_or_child_environment(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    monkeypatch.delenv("MCP_NOTICES_KEY", raising=False)
    with pytest.raises(ValueError, match="^invalid_mcp_config$"):
        Mount(cfg)
    assert not steps(tmp_path)


def test_missing_binary_does_not_expose_server_or_command_path(connect):
    from dataclasses import replace
    r = connect()
    route = r.app.extension.groups[ROOM.key][0]
    path = str(r.root / "private-missing")
    route = replace(route, server=replace(route.server, command=(path,)))
    result = client.call(route, {"query": "公开"}, 5, lambda: None, boundary=Egress.bind("查公告"))
    assert result.code == "service_unavailable" and path not in str((result, route))
    assert not result.text and not steps(r.root)
