"""Provider failures cannot create a job even if a partial response parses as JSON."""
import json
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest

from evals.v3.scenarios import MONTHLY
from wechat_agent.v3.contracts import Message
from wechat_agent.v3.hosted.providers import NativeRead, provider_for

from .support import ALICE, MONTH, NATIVE_MONTH, ROOM, deliver


def execute(rig):
    run = rig.app.receive(ROOM, Message("new", ALICE, MONTHLY, rig.now[0], True))
    assert rig.app.work_one() == run
    return rig.app.status(ROOM, ALICE, run)


@pytest.mark.parametrize("finish", ["length", "content_filter", "incomplete", "tool_calls", None])
def test_valid_json_from_interrupted_response_is_never_an_action(rig, finish):
    rig.model.chat = lambda **_: SimpleNamespace(content=json.dumps(MONTH), finish_reason=finish)
    status = execute(rig)
    assert not rig.app.jobs(ROOM, ALICE)
    assert "model_incomplete" in {item["code"] for item in status["trace"]}
    fallback = deliver(rig)
    assert fallback.kind == "text" and 0 < len(fallback.text) < 30 and "create" not in fallback.text


@pytest.mark.parametrize("error,code", [
    (TimeoutError("confidential"), "model_timeout"),
    (httpx.ConnectError("confidential"), "model_connection"),
    (httpx.ReadError("confidential"), "model_transport"),
    (RuntimeError("OpenAI-compat HTTP 429: confidential"), "model_rate_limit"),
    (RuntimeError("HTTP 403: confidential"), "model_auth"),
    (RuntimeError("HTTP 500: confidential"), "model_server"),
])
def test_failure_category_without_provider_text_or_automatic_replay(rig, error, code):
    def fail(**kw):
        raise error
    rig.model.chat = fail
    status = execute(rig)
    assert status["model_calls"] == 1 and rig.app.work_one() is None and not rig.app.jobs(ROOM, ALICE)
    assert code in {item["code"] for item in status["trace"]}
    assert "confidential" not in json.dumps(status) + deliver(rig).text


def test_chat_completions_omitted_finish_marker_is_not_success(rig):
    args = SimpleNamespace(model="fixture", codex_auth=None, base_url="http://127.0.0.1:8080/v1")
    with closing(provider_for(args)) as provider:
        rig.app.provider = provider
        provider._client.close()
        data = {"choices": [{"message": {"content": json.dumps(MONTH)}}]}
        provider._client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=data)))
        execute(rig)
        assert not rig.app.jobs(ROOM, ALICE)


@pytest.mark.parametrize("terminal, accepted", [
    ("response.completed", True), ("response.failed", False), ("response.incomplete", False), ("", False),
])
def test_codex_requires_positive_end_of_stream(tmp_path, rig, terminal, accepted):
    args = SimpleNamespace(model="fixture", codex_auth=tmp_path / "unused")
    item = {
        "type": "function_call",
        "id": "fc1",
        "call_id": "c1",
        "name": "schedule",
        "arguments": json.dumps(NATIVE_MONTH),
    }
    payload = [{"type": "response.output_item.done", "item": item}]
    if terminal:
        payload.append({"type": terminal, "response": {"output": [item], "status": terminal.split(".")[-1]}})
    rig.app.native_read = NativeRead("responses", "fixture", actions=True)
    stream = "".join("data: " + json.dumps(p) + "\n\n" for p in payload) + "data: [DONE]\n\n"
    with closing(provider_for(args)) as provider:
        rig.app.provider = provider
        provider._get_credentials = lambda **kw: ("fixture", "fixture")
        provider._client.close()
        final = 'data: {"type":"response.output_text.delta","delta":"ok"}\n\ndata: {"type":"response.completed","response":{}}\n\n'
        replies = iter([stream, final])
        provider._client = httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, text=next(replies)))
        )
        execute(rig)
        assert bool(rig.app.jobs(ROOM, ALICE)) is accepted
