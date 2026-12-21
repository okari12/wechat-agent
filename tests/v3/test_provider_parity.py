"""A04. Identical operations through both HTTP codecs, without live credentials."""

import json
from types import SimpleNamespace

import httpx
import pytest

from evals.v3.scenarios import MONTHLY
from wechat_agent.providers import base
from wechat_agent.v3.contracts import Message
from wechat_agent.v3.hosted.providers import NativeRead, provider_for

from .support import ALICE, ANALYSIS, MONTH, NATIVE_MONTH, ROOM, deliver
from .test_media import photos as photos  # noqa: PLC0414 - shared pytest fixture
from .test_native_protocol import compat, sse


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
        if isinstance(result, tuple):
            name, args = result
            item = {
                "type": "function_call",
                "id": "fc_sample",
                "call_id": "call1",
                "name": name,
                "arguments": json.dumps(args),
            }
            return sse(item, output=[item]) if kind == "responses" else compat(item)
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        if kind == "responses":
            rows = [
                {"type": "response.output_text.delta", "delta": text},
                {
                    "type": "response.completed",
                    "response": {
                        "usage": {
                            "input_tokens": 60,
                            "output_tokens": 8,
                            "input_tokens_details": {"cached_tokens": 12},
                        }
                    },
                },
            ]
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


def connect(r, *, vision=False):
    r.app.native_read = NativeRead(r.app.provider.protocol, "sample", image_in=vision, actions=True)


def start(r, key="ask", text=MONTHLY):
    return r.app.receive(ROOM, Message(key, ALICE, text, r.at, True))


def test_late_paid_response_is_traced_even_when_cancelled(codec):
    r = codec
    rid = start(r)

    def late():
        assert r.app.cancel(ROOM, ALICE, rid)
        return MONTH

    r.model.replies = [late]
    assert r.app.work_one() == rid
    status = r.app.status(ROOM, ALICE, rid)
    assert status["state"] == "cancelled" and not r.app.jobs(ROOM, ALICE)
    assert not r.app.delivery.claim(ROOM, "desk")
    assert sum(x["tokens_in"] for x in status["trace"]) == 60
    assert sum(x["tokens_out"] for x in status["trace"]) == 8


def test_same_deadline_and_one_logical_call_after_preconnect_failures(codec):
    r = codec
    r.model.replies = [httpx.ConnectError("hidden"), httpx.ConnectTimeout("private"), "北京。"]
    rid = start(r, text="故宫在哪座城市？")
    assert r.app.work_one() == rid
    assert r.delays == [0.3, 0.9]
    assert [timeout for _, timeout in r.requests] == pytest.approx([20, 19.7, 18.8])
    assert all("tools" not in q and q == r.requests[0][0] for q, t in r.requests)
    assert r.app.status(ROOM, ALICE, rid)["model_calls"] == 1
    assert start(r, text="故宫在哪座城市？") == rid and r.app.work_one() is None
    assert deliver(r).text == "北京。" and not r.app.delivery.claim(ROOM, "desk")


def test_read_timeout_after_committed_schedule_never_repeats_write(codec):
    r = codec
    connect(r)
    r.model.replies = [("schedule", NATIVE_MONTH), "好的", httpx.ReadTimeout("confidential")]
    first = start(r)
    assert r.app.work_one() == first
    deliver(r)
    follow = start(r, "again", "为什么是这一天")
    assert r.app.work_one() == follow
    status = r.app.status(ROOM, ALICE, follow)
    assert status["reason"] == "model_unavailable"
    assert any(x["code"] == "model_timeout" for x in status["trace"])
    assert not r.delays and len(r.requests) == 3
    assert start(r) == first and r.app.work_one() is None
    assert len(r.app.jobs(ROOM, ALICE)) == 1
    assert "confidential" not in str(status) + deliver(r).text


def test_no_duplicate_model_call_after_tool_commit_is_rolled_back(codec):
    r = codec
    with r.app.store.write() as db:
        db.execute("CREATE TRIGGER halt BEFORE INSERT ON outbox BEGIN SELECT raise(ABORT,'stop'); END")
    connect(r)
    r.model.replies = [("schedule", NATIVE_MONTH), "好的"]
    rid = start(r)
    assert r.app.work_one() == rid and not r.app.jobs(ROOM, ALICE)
    with r.app.store.write() as db:
        db.execute("DROP TRIGGER halt")
    r.now[0] += 2000
    r.app.provider = SimpleNamespace(chat=lambda **kw: pytest.fail("already planned"))
    assert r.app.work_one() == rid
    assert len(r.requests) == 2 and len(r.app.jobs(ROOM, ALICE)) == 1
    assert "2027-01-04" in deliver(r).text


def test_text_only_codec_never_receives_images_and_vision_uses_its_own_shape(codec, photos):
    from .test_media import offer, picture, put

    r = codec
    put(r, offer(r, "mine"), picture())
    r.app.provider.supports_vision = False

    def view(key, vision):
        connect(r, vision=vision)
        r.app.provider.supports_vision = vision
        rid = r.app.receive(ROOM, Message(key, ALICE, "看看图", r.at, True, reply_to="mine"))
        assert r.app.work_one() == rid
        return deliver(r).text

    r.model.replies = ["当前连接不能看图。"]
    assert "看图" in view("ask", False) and len(r.requests) <= 1
    before = len(r.requests)
    r.model.replies = ["看到图片了。"]
    assert "看到图片了" in view("again", True)
    bodies = [json.dumps(q) for q, t in r.requests]
    assert len(bodies) == before + 1 and all("data:image" not in b for b in bodies[:-1])
    assert "data:image" in bodies[-1]
    image_kind = "input_image" if r.codec == "responses" else "image_url"
    assert '"type": "' + image_kind + '"' in bodies[-1]


def test_created_group_report_survives_later_timeout(codec):
    r = codec
    r.app.backfill(ROOM, [Message("past", ALICE, "资料校对完成", r.at - 7 * 86400000)])
    connect(r)
    r.model.replies = [
        ("group_report", {"period": "previous_week", "format": "image"}),
        "好。",
        ANALYSIS,
        httpx.ReadTimeout("private"),
    ]
    rid = start(r, text="把上周的群聊总结成长图")
    assert r.app.work_one() == rid
    assert r.app.report(ROOM, rid)
    packet = deliver(r)
    assert packet.kind == "image"
    file = r.app.store.root / packet.asset
    image = file.read_bytes()
    another = start(r, "second", "换个标题吧")
    assert r.app.work_one() == another
    assert r.app.status(ROOM, ALICE, another)["reason"] == "model_unavailable"
    assert file.read_bytes() == image and r.app.report(ROOM, rid)
    assert len(r.requests) == 4 and not r.delays
