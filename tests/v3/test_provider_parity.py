"""A04. Identical operations through both HTTP codecs, without live credentials."""

import json
from types import SimpleNamespace

import httpx
import pytest

from evals.v3.scenarios import MONTHLY
from wechat_agent.providers import base
from wechat_agent.v3.contracts import Message
from wechat_agent.v3.hosted.providers import provider_for

from .support import ALICE, MONTH, ROOM


@pytest.fixture(params=["compat", "responses"])
def codec(request, tmp_path, rig, monkeypatch):
    kind = request.param
    args = SimpleNamespace(
        model="sample",
        codex_auth=tmp_path / "unused" if kind == "responses" else None,
        base_url="http://127.0.0.1:8100/v1",
    )
    provider = provider_for(args)
    provider._client.close()
    if kind == "responses":
        provider._get_credentials = lambda **kw: ("sample", "sample")
    calls = []

    def respond(req):
        body = json.loads(req.content)
        calls.append((body, req.extensions["timeout"]["read"]))
        result = rig.model.replies.pop(0)
        if callable(result):
            result = result()
        if isinstance(result, Exception):
            raise result
        if isinstance(result, httpx.Response):
            return result
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        if kind == "responses":
            usage = {"input_tokens": 60, "output_tokens": 8, "input_tokens_details": {"cached_tokens": 12}}
            rows = [{"type": "response.output_text.delta", "delta": text},
                    {"type": "response.completed", "response": {"usage": usage}}]
            return httpx.Response(200, text="".join("data: " + json.dumps(item) + "\n\n" for item in rows))
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": text}}],
                "usage": {"prompt_tokens": 60, "completion_tokens": 8, "prompt_cache_hit_tokens": 12},
            },
        )

    provider._client = httpx.Client(transport=httpx.MockTransport(respond))
    rig.app.provider = provider
    rig.at = rig.now[0]
    rig.codec = kind
    rig.requests = calls
    rig.delays = []

    def advance(seconds):
        rig.delays.append(seconds)
        rig.now[0] += round(seconds * 1000)

    monkeypatch.setattr(base, "time", SimpleNamespace(monotonic=lambda: rig.now[0] / 1000, sleep=advance))
    try:
        yield rig
    finally:
        provider.close()


def start(r, key="ask", text=MONTHLY):
    return r.app.receive(ROOM, Message(key, ALICE, text, r.at, True))


def test_late_paid_response_is_traced_even_when_cancelled(codec):
    rid = start(codec)

    def late():
        assert codec.app.cancel(ROOM, ALICE, rid)
        return MONTH

    codec.model.replies = [late]
    assert codec.app.work_one() == rid
    status = codec.app.status(ROOM, ALICE, rid)
    assert status["state"] == "cancelled" and not codec.app.jobs(ROOM, ALICE)
    assert not codec.app.delivery.claim(ROOM, "desk")
    assert sum(x["tokens_in"] for x in status["trace"]) == 60
    assert sum(x["tokens_out"] for x in status["trace"]) == 8
