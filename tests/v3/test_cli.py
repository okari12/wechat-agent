"""Black box. Run the packaged entry point against a loopback Chat Completions stub."""
import json
import os
import secrets
import subprocess
import sys
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from queue import Queue
from threading import Event, Thread

import httpx
import pytest

from evals.v3.scenarios import MONTHLY
from wechat_agent.v3.contracts import Scope, digest

from .http_support import handshake
from .support import NATIVE_MONTH


class Stub(BaseHTTPRequestHandler):
    def do_POST(self):
        incoming = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, incoming))
        if incoming.get("tools") and not any(m.get("role") == "tool" for m in incoming["messages"]):
            tool = {
                "id": "set",
                "type": "function",
                "function": {"name": "schedule", "arguments": json.dumps(NATIVE_MONTH)},
            }
            choice = {"message": {"content": None, "tool_calls": [tool]}, "finish_reason": "tool_calls"}
        else:
            choice = {"message": {"content": "好。"}, "finish_reason": "stop"}
        reply = json.dumps({"choices": [choice]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *_):
        pass


def command(root, endpoint):
    return [
        sys.executable,
        "-B",
        "-m",
        "wechat_agent.v3",
        "--data",
        str(root),
        "--port",
        "0",
        "--account",
        "sample",
        "--peer",
        "test-group",
        "--device",
        "desk",
        "--member",
        "owner",
        "--model",
        "fixture",
        "--base-url",
        endpoint,
        "--native-read",
        "--native-actions",
    ]


@contextmanager
def service(root, endpoint):
    key = secrets.token_urlsafe(32)
    env = dict(os.environ, WECHAT_V3_ADAPTER_TOKEN=key, WECHAT_V3_MODEL_KEY="")
    proc = subprocess.Popen(command(root, endpoint), env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, cwd=Path(__file__).resolve().parents[2])
    output = Queue()
    reader = Thread(target=lambda: output.put(proc.stdout.readline()))
    reader.start()
    try:
        line = output.get(timeout=8)
        assert "127.0.0.1:" in line and key not in line
        with httpx.Client(base_url=json.loads(line)["endpoint"] + "/v3/", trust_env=False,
                          headers={"Authorization": "Bearer " + key, "X-V3-Binding": digest(
                              Scope("sample", "group", "test-group").key, "desk")}, timeout=4) as client:
            handshake(client)
            yield client
    finally:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=6)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)
            raise
        reader.join(timeout=2)
        _, errors = proc.communicate(timeout=2)
        assert key not in errors and MONTHLY not in errors


def test_entrypoint_rejects_missing_adapter_credential(tmp_path):
    env = dict(os.environ, WECHAT_V3_ADAPTER_TOKEN="")
    result = subprocess.run(
        command(tmp_path, "http://127.0.0.1:1"),
        env=env,
        timeout=6,
        capture_output=True,
        text=True,
        check=False,
        cwd=Path(__file__).resolve().parents[2],
    )
    assert result.returncode != 0 and "WECHAT_V3_ADAPTER_TOKEN" in result.stderr
    assert not (tmp_path / "v3.sqlite3").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Linux application process lifecycle")
def test_loopback_provider_and_restart_after_permission(tmp_path):
    with HTTPServer(("127.0.0.1", 0), Stub) as model:
        model.requests = []
        thread = Thread(target=model.serve_forever, kwargs={"poll_interval": 0.03})
        thread.start()
        url = f"http://127.0.0.1:{model.server_port}/v1"
        try:
            with service(tmp_path, url) as client:
                source = {"key": "a", "text": MONTHLY, "at": time.time_ns() // 1000000,
                          "actor": "owner", "addressed": True}
                run = client.post("events", json=source).json()["run"]
                packet = None
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    packet = client.post("outbox/claim", json={"ready": True}).json()["packet"]
                    if packet:
                        break
                    Event().wait(0.04)
                assert packet and "已设置" in packet["text"]
                args = {"attempt": packet["attempt"]}
                assert client.post("outbox/begin", json=args).json()["permit"]
            with service(tmp_path, url) as client:
                assert client.post("events", json=source).json()["run"] == run
                assert not client.post("outbox/begin", json=args).json()["permit"]
                assert client.post("outbox/claim", json={"ready": True}).json()["packet"] is None
                assert client.post("outbox/receipt", json=dict(args, result="confirmed")).json() == {
                    "state": "confirmed"}
            (path, body), (_, final) = model.requests
            assert path == "/v1/chat/completions" and body["model"] == "fixture"
            assert MONTHLY in body["messages"][-1]["content"] and body.get("tools")
            assert final["messages"][-1]["tool_call_id"] == "set" and "pending_commit" in final["messages"][-1]["content"]
        finally:
            model.shutdown()
            thread.join(timeout=3)


def test_initial_grants_and_scope_are_one_transaction(tmp_path):
    import sqlite3
    from contextlib import closing

    from wechat_agent.v3.app import Application
    from wechat_agent.v3.persistence.storage import capabilities
    from wechat_agent.v3.policy.access import bind_local

    scope = Scope("sample", "group", "workshop")
    with closing(Application(tmp_path, provider=None)) as app:
        with app.store.write() as db:
            db.execute("CREATE TRIGGER fail_bind BEFORE INSERT ON grants "
                       "BEGIN SELECT raise(ABORT,'blocked'); END")
        with pytest.raises(sqlite3.IntegrityError):
            bind_local(app.store, scope, "owner")
        with app.store.write() as db:
            assert db.execute("SELECT count(*) FROM scopes").fetchone()[0] == 0
            db.execute("DROP TRIGGER fail_bind")
        bind_local(app.store, scope, "owner")
        app.grant(scope, "owner", set())
        bind_local(app.store, scope, "owner")
        with app.store.read() as db:
            assert "schedule.report" not in capabilities(db, scope.key, "owner")
            assert not db.execute("SELECT * FROM grants").fetchall()
        with pytest.raises(ValueError):
            bind_local(app.store, Scope("sample", "group", "another"), "owner")
        app.configure(scope, enabled=False)
        with pytest.raises(ValueError):
            bind_local(app.store, scope, "owner")
