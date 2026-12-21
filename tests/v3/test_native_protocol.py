"""Wire fixtures for the two protocols. No real keys, model or external HTTP."""

import json
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest

from wechat_agent.v3.hosted.providers import NativeRead, provider_for

TOOLS = [{"type": "function", "function": {"name": "web_fetch", "parameters": {"type": "object"}}}]
CALL = {
    "type": "function_call",
    "id": "fc_item",
    "call_id": "c-1",
    "name": "web_fetch",
    "arguments": '{"source":"link1"}',
}
SEARCH = {
    "type": "web_search_call",
    "id": "search1",
    "status": "completed",
    "action": {"type": "search", "sources": [{"type": "url", "url": "https://example.org/article"}]},
}


def sse(*items, output=(), before=(), after=(), finish=True, model=None):
    events = list(before)
    events.extend({"type": "response.output_item.done", "item": item} for item in items)
    if finish:
        events.append(
            {
                "type": "response.completed",
                "response": {
                    **({"model": model} if model else {}),
                    "status": "completed",
                    "output": list(output),
                    "usage": {"input_tokens": 50, "output_tokens": 3},
                },
            }
        )
    return httpx.Response(200, text="".join("data: " + json.dumps(e) + "\n\n" for e in [*events, *after]))


def compat(*calls, finish="tool_calls"):
    parsed = [
        {
            "id": c.get("call_id"),
            "type": "function",
            "function": {"name": c["name"], "arguments": c["arguments"]},
        }
        for c in calls
    ]
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": "draft", "tool_calls": parsed}, "finish_reason": finish}]},
    )


@pytest.fixture
def wire(tmp_path):
    with (
        closing(provider_for(SimpleNamespace(codex_auth=tmp_path / "absent", model="sample"))) as responses,
        closing(
            provider_for(SimpleNamespace(codex_auth=None, base_url="https://example.org", model="sample"))
        ) as chat,
    ):
        responses._get_credentials = lambda **kw: ("fake", "fake")
        bodies = []

        def send(kind, reply, *, tools=TOOLS, **kwargs):
            def respond(req):
                bodies.append(json.loads(req.content))
                return reply

            p = {"responses": responses, "chat": chat}[kind]
            p._client.close()
            p._client = httpx.Client(transport=httpx.MockTransport(respond))
            return p.chat(instructions="task", messages=[], tools=tools, **kwargs)

        send.bodies = bodies
        yield send


@pytest.mark.parametrize("seen", [True, False])
def test_terminal_snapshot_and_completed_items_are_one_call(wire, seen):
    reason = {"type": "reasoning", "id": "rs", "encrypted_content": "opaque", "summary": []}
    res = wire("responses", sse(*([CALL] if seen else []), output=[reason, CALL]))
    assert res.finish_reason == "tool_calls"
    assert [(c.call_id, c.name, c.arguments) for c in res.tool_calls] == [
        ("c-1", "web_fetch", {"source": "link1"})
    ]
    assert res.continuation[0]["encrypted_content"] == "opaque" and "opaque" not in repr(res)


def test_provider_events_not_converted_to_local_requests(wire):
    tools = [*TOOLS, {"type": "web_search"}, {"type": "image_generation"}]
    image = {"type": "image_generation_call", "status": "completed", "id": "ig", "result": "not-logged"}
    res = wire("responses", sse(SEARCH, output=[SEARCH, image, CALL]), tools=tools, reasoning_effort="medium")
    assert [t["type"] for t in wire.bodies[-1]["tools"]] == ["function", "web_search", "image_generation"]
    assert len(res.tool_calls) == 1 and [c.kind for c in res.hosted_calls] == [
        "web_search",
        "image_generation",
    ]
    assert res.hosted_calls[0].sources == ("https://example.org/article",)
    assert "not-logged" not in repr(res) and res.hosted_calls[1].result == "not-logged"
    assert wire.bodies[-1]["reasoning"]["effort"] == "medium"
    wire("responses", sse(output=[CALL]))
    assert wire.bodies[-1]["reasoning"]["effort"] == "low"


@pytest.mark.parametrize("kind", ["responses", "chat"])
@pytest.mark.parametrize(
    "change",
    [
        {"arguments": "{"},
        {"arguments": '["x"]'},
        {"arguments": '{"x":1,"x":2}'},
        {"arguments": '{"x":NaN}'},
        {"call_id": ""},
        {"name": ""},
        {"arguments": "null"},
    ],
)
def test_no_malformed_arguments_turn_into_a_valid_empty_object(wire, kind, change):
    item = dict(CALL, **change)
    r = wire(kind, sse(output=[item]) if kind == "responses" else compat(item))
    assert not r.tool_calls and r.finish_reason == "incomplete"


@pytest.mark.parametrize(
    "reply",
    [
        lambda: sse(CALL, output=[dict(CALL, arguments="{}")]),
        lambda: sse(CALL, output=[dict(CALL, call_id="different")]),
        lambda: sse(
            CALL,
            output=[CALL],
            before=[{"type": "response.function_call_arguments.delta", "item_id": "fc_item", "delta": "{}"}],
        ),
        lambda: sse(CALL, finish=False),
        lambda: sse(CALL, output=[CALL], after=[{"type": "response.output_item.done", "item": CALL}]),
        lambda: sse(before=[{"type": "response.output_item.added", "item": dict(CALL, arguments="")}]),
        lambda: sse(output=[CALL, dict(CALL, status="in_progress")]),
        lambda: sse(output=[dict(CALL, type="unknown_tool_call")]),
    ],
)
def test_conflict_interruption_and_unfinished_items_never_execute(wire, reply):
    r = wire("responses", reply())
    assert not r.tool_calls and r.finish_reason == "incomplete"


@pytest.mark.parametrize(
    "reply",
    [
        lambda: compat(CALL, finish="stop"),
        lambda: compat(CALL, dict(CALL, name="second")),
        lambda: compat(CALL, finish="length"),
        lambda: compat(),
    ],
)
def test_chat_rejects_inconsistent_end(wire, reply):
    r = wire("chat", reply())
    assert not r.tool_calls and r.finish_reason == "incomplete"


def message(text, *, phase="final_answer", status="completed", ident="m"):
    return {
        "type": "message",
        "id": ident,
        "role": "assistant",
        "phase": phase,
        "status": status,
        "content": [{"type": "output_text", "text": text}],
    }


@pytest.mark.parametrize(
    "output",
    [
        [],
        [dict(message(""), content=[{"type": "refusal", "refusal": "no"}])],
        [message("draft", status="incomplete")],
        [message("draft", phase="commentary")],
    ],
)
def test_refusal_and_withdrawn_outputs_never_fall_back_to_draft(wire, output):
    res = wire(
        "responses", sse(output=output, before=[{"type": "response.output_text.delta", "delta": "draft"}])
    )
    assert not res.content and not res.tool_calls and res.finish_reason == "incomplete"


def test_only_final_message_is_deliverable(wire):
    out = [message("draft", phase="commentary", ident="d"), message("final")]
    events = [
        {"type": "response.output_text.delta", "item_id": key, "delta": text, "content_index": 0}
        for key, text in (("d", "draft"), ("m", "final"))
    ]
    res = wire("responses", sse(output=out, before=events))
    assert res.content == "final" and res.finish_reason == "stop"


def test_interleaved_continuation_uses_authoritative_item_order(wire):
    from wechat_agent.providers.codex_responses import (
        _convert_messages_to_responses_input as convert,
    )
    from wechat_agent.v3.execution.loop import _assistant

    reason = {"type": "reasoning", "id": "r", "encrypted_content": "opaque", "summary": []}
    call2 = dict(CALL, id="f2", call_id="two")
    items = [reason, CALL, dict(reason, id="r2"), call2]
    res = wire("responses", sse(call2, CALL, output=items))
    assert [c.call_id for c in res.tool_calls] == ["c-1", "two"]
    assert [row["id"] for row in convert([_assistant(res, NativeRead("responses", "sample"))])] == [
        "r",
        "fc_item",
        "r2",
        "f2",
    ]


@pytest.mark.parametrize("state", ["failed", "incomplete", "cancelled"])
def test_nonbillable_answer_and_actual_billing_are_separate(wire, state):
    res = wire(
        "responses",
        sse(
            before=[
                {
                    "type": "response." + state,
                    "response": {"model": "actual", "usage": {"input_tokens": 44, "output_tokens": 77}},
                }
            ],
            finish=False,
        ),
    )
    assert (res.raw_model, res.input_tokens, res.output_tokens, res.finish_reason) == (
        "actual",
        44,
        77,
        "incomplete",
    )


@pytest.mark.parametrize(
    "kind,limit", [("responses", "max_output_tokens"), ("chat", "max_completion_tokens")]
)
def test_verified_output_limit_is_sent_to_wire(wire, kind, limit):
    wire(kind, sse(output=[CALL]) if kind == "responses" else compat(CALL), max_output_tokens=751)
    assert wire.bodies[-1][limit] == 751


@pytest.mark.parametrize("protocol,carry", [("responses", False), ("chat", True), ("chat", False)])
def test_controller_to_wire_and_back_to_one_delivery(tmp_path, monkeypatch, protocol, carry):
    import sqlite3

    from wechat_agent.v3.app import Application, Message

    from .support import ALICE, ROOM

    monkeypatch.delenv("WECHAT_V3_MODEL_KEY", raising=False)
    cfg = SimpleNamespace(
        codex_auth=tmp_path / "never-read" if protocol == "responses" else None,
        base_url="https://model.invalid/v1",
        model="sample",
        native_read=True,
        native_effort=True,
        chat_continuation=carry,
    )
    profile = NativeRead(protocol, "sample", False, True, chat_continuation=carry)
    marker = "opaque-test-continuation"
    reasoning = {"type": "reasoning", "id": "r-1", "encrypted_content": marker, "summary": []}
    call = dict(CALL, name="recall", arguments=json.dumps({"collections": ["chat"], "query": "周会"}))
    message = {
        "type": "message",
        "role": "assistant",
        "id": "m",
        "status": "completed",
        "content": [{"type": "output_text", "text": "周会定在周三。"}],
    }
    bodies = []

    def respond(request):
        body = json.loads(request.content)
        bodies.append(body)
        if protocol == "responses":
            return sse(output=[reasoning, call] if len(bodies) == 1 else [message])
        if len(bodies) == 1:
            data = compat(call).json()
            data["choices"][0]["message"]["reasoning_content"] = marker
        else:
            data = {"choices": [{"finish_reason": "stop", "message": {"content": "周会定在周三。"}}]}
        return httpx.Response(200, json=data)

    now = 1_798_000_000_000
    with (
        closing(provider_for(cfg)) as p,
        closing(
            Application(tmp_path / "service", provider=p, clock=lambda: now, merge_ms=0, native_read=profile)
        ) as app,
    ):
        p._client.close()
        p._client = httpx.Client(transport=httpx.MockTransport(respond))
        p._get_credentials = lambda **kw: ("fake", "fake")
        app.configure(ROOM, enabled=True)
        app.grant(ROOM, ALICE, {"history.read"})
        app.receive(ROOM, Message("old", "bob", "周会定在周三", now - 86400000, author="小李"))
        rid = app.receive(ROOM, Message("ask", ALICE, "我们会议是哪天", now, True))
        assert app.work_one() == rid and len(bodies) == 2
        if protocol == "responses":
            assert all(t["type"] == "function" for t in bodies[0]["tools"])
            assert bodies[0]["reasoning"]["effort"] == "low" and bodies[1]["reasoning"]["effort"] == "medium"
            assert bodies[1]["input"][1:3] == [reasoning, call]
            last = bodies[1]["input"][-1]
            assert last["type"] == "function_call_output" and last["call_id"] == "c-1"
            assert "周会定在周三" in last["output"]
        else:
            assert bodies[0]["reasoning_effort"] == "low" and bodies[1]["reasoning_effort"] == "medium"
            tool = bodies[1]["messages"][-1]
            assert (
                tool["role"] == "tool" and tool["tool_call_id"] == "c-1" and "周会定在周三" in tool["content"]
            )
            assert (marker in str(bodies[1])) == carry
        packet = app.delivery.claim(ROOM, "desk")
        assert packet.text == "周会定在周三。" and app.delivery.begin(ROOM, "desk", packet.attempt)
        app.delivery.receipt(ROOM, "desk", packet.attempt, "confirmed")
        assert app.status(ROOM, ALICE, rid)["outcome"] == "confirmed" and not app.delivery.claim(ROOM, "desk")
        with closing(sqlite3.connect(app.store.path.as_uri() + "?mode=ro", uri=True)) as db:
            assert all(marker not in statement for statement in db.iterdump())
        assert marker not in repr(app.status(ROOM, ALICE, rid))
