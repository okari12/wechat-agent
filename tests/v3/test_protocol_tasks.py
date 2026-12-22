"""Protocol IDs, blocked batches and replay boundaries through the production provider clients."""

import json
from contextlib import ExitStack
from types import SimpleNamespace

import httpx
import pytest

from wechat_agent.v3.app import Application
from wechat_agent.v3.hosted.providers import NativeRead, provider_for

from .native_support import ARTICLE, Reader, receive, run, tools
from .support import ALICE, MONTH, ROOM, deliver
from .test_compound_tasks import END, PRIMARY, SECOND
from .test_native_protocol import compat, sse


def fc(cid, name, args):
    return {
        "type": "function_call",
        "id": "fc_" + cid,
        "call_id": cid,
        "name": name,
        "arguments": json.dumps(args),
    }


FIND = fc("call_0", "web_search", {"query": "行星 北京"})
OPEN = fc("call_0", "web_fetch", {"target": "hit1"})
WRITE = fc("call_1", "schedule", {"op": "create", "trigger": MONTH["trigger"], "text": MONTH["text"], "evidence": SECOND[3:]})


@pytest.fixture(params=["responses", "chat", "continuing_chat"])
def wire_task(request, tmp_path, monkeypatch):
    monkeypatch.delenv("WECHAT_V3_MODEL_KEY", raising=False)
    responses = request.param == "responses"
    carry = request.param == "continuing_chat"
    cfg = SimpleNamespace(
        codex_auth=tmp_path / "unused" if responses else None,
        base_url="https://model.invalid/v1",
        model="sample",
        native_read=True,
        chat_continuation=carry,
    )
    profile = NativeRead(
        "responses" if responses else "chat", "sample", actions=True, chat_continuation=carry
    )
    r = SimpleNamespace(
        now=[1_798_000_000_000],
        replies=[],
        bodies=[],
        web=Reader(),
        protocol=profile.protocol,
        continuing=carry,
    )

    def respond(req):
        r.bodies.append(json.loads(req.content))
        item = r.replies.pop(0)
        final = isinstance(item, str)
        if responses:
            message = {
                "type": "message",
                "role": "assistant",
                "id": "m",
                "status": "completed",
                "content": [{"type": "output_text", "text": item}],
            }
            return sse(output=[message] if final else item)
        if final:
            return httpx.Response(
                200, json={"choices": [{"finish_reason": "stop", "message": {"content": item}}]}
            )
        body = compat(*item).json()
        body["choices"][0]["message"]["reasoning_content"] = "private-continuation"
        return httpx.Response(200, json=body)

    with ExitStack() as stack:

        def create():
            p = provider_for(cfg)
            stack.callback(p.close)
            p._client.close()
            p._client = httpx.Client(transport=httpx.MockTransport(respond))
            p._get_credentials = lambda **kw: ("fake", "fake")
            a = Application(
                tmp_path / "db",
                web=r.web,
                provider=p,
                clock=lambda: r.now[0],
                native_read=profile,
                merge_ms=0,
            )
            stack.callback(a.close)
            return a

        r.reopen = create
        r.app = create()
        r.app.configure(ROOM, enabled=True)
        r.app.set_web(ROOM, enabled=True, search=True)
        r.app.grant(ROOM, ALICE, {"history.read", "links.read", "web.search", "schedule.repeat"})
        yield r


@pytest.mark.parametrize("restart", ["handoff", "backoff"])
def test_fresh_provider_history_can_restart_its_call_numbers(wire_task, restart):
    r = wire_task
    r.web.pages = [[ARTICLE], ARTICLE]
    r.replies = [[FIND], [OPEN], "原文提到周五。"]
    rid = receive(r, PRIMARY + " 并核对原文")
    if restart == "handoff":
        assert r.app.work_one(lane="chat") == rid and not r.web.calls
    else:

        def flaky(query, **kw):
            pages = r.web.search(query, **kw)
            return pages, [{"provider": "search", "detail": "ok" if pages else "upstream_503"}]

        r.web.search_with_attempts = flaky
        r.web.pages.insert(0, [])
        assert r.app.work_one() == rid and len(r.web.calls) == 1
        r.now[0] += 600
    r.app.close()
    r.app = r.reopen()
    assert r.app.work_one(lane="share") == rid
    assert len(r.bodies) == 3 and [w[0] for w in r.web.calls] == ["search"] * (1 + (restart == "backoff")) + [
        "read"
    ]
    assert "previous_observations" in str(r.bodies[1])
    assert "private-continuation" not in str(r.bodies[1])
    assert "周五" in deliver(r).text
    assert r.app.status(ROOM, ALICE, rid)["outcome"] == "confirmed"


@pytest.mark.parametrize("reverse", [True, False])
def test_mixed_batch_is_a_no_op_then_replanned_in_budget(wire_task, reverse):
    r = wire_task
    pair = [WRITE, FIND] if reverse else [FIND, WRITE]
    again = [fc(f"retry_{n}", op["name"], json.loads(op["arguments"])) for n, op in enumerate(pair)]
    r.web.pages = [[ARTICLE]]
    r.replies = [pair, [again[0]], [again[1]], END]
    rid = run(r, PRIMARY + SECOND)
    assert len(r.bodies) == 4 and len(r.web.calls) == 1
    if r.protocol == "responses":
        assert r.bodies[1]["parallel_tool_calls"] is False
        results = [
            (m["call_id"], m["output"]) for m in r.bodies[1]["input"] if m["type"] == "function_call_output"
        ]
    else:
        assert all("parallel_tool_calls" not in b for b in r.bodies)
        assert ("private-continuation" in str(r.bodies[1])) == r.continuing
        results = [(m["tool_call_id"], m["content"]) for m in r.bodies[1]["messages"] if m["role"] == "tool"]
    assert [i for i, _ in results] == [op["call_id"] for op in pair]
    assert all(json.loads(body)["safe_code"] == "split_required" for _, body in results)
    assert all("分轮" in json.loads(body)["hint"] and "未执行" in json.loads(body)["hint"] for _, body in results)
    assert [j.text for j in r.app.jobs(ROOM, ALICE)] == ["发月报"]
    text = deliver(r).text
    assert "周五" in text and "发月报" in text and "周一" not in text
    assert not r.app.delivery.claim(ROOM, "desk")
    with r.app.store.read() as db:
        assert db.execute("SELECT tools FROM read_runs WHERE run=?", (rid,)).fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM diagnostic_steps WHERE run=?", (rid,)).fetchone()[0] == 2
        assert (
            db.execute("SELECT count(*) FROM trace WHERE run=? AND code='split_required'", (rid,)).fetchone()[
                0
            ]
            == 1
        )


@pytest.mark.parametrize("same_batch", [True, False])
def test_duplicate_id_inside_an_unbroken_transcript_is_invalid(trial, same_batch):
    r = trial
    r.web.pages = [[ARTICLE], ARTICLE]
    first = ("zero", "web_search", {"query": "行星 北京"})
    second = ("zero", "web_fetch", {"target": "hit1"})
    r.model.replies = [tools(first, second)] if same_batch else [tools(first), tools(second)]
    rid = run(r, PRIMARY + " 并核对原文")
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "invalid_output"
    assert len(r.web.calls) == int(not same_batch)


@pytest.mark.parametrize("duplicate", [False, True])
def test_large_rebuilt_history_resets_pairing_but_keeps_operation_signatures(trial, duplicate):
    from wechat_agent.v3.policy.budget import Budget

    from .native_support import result

    r = trial
    r.app.budget = Budget(window=10000)
    # Force a restart on the full token projection, even with cheap ASCII continuation text.
    opaque = ({"type": "reasoning", "encrypted_content": "never-copy" * 3000},)
    r.web.pages = [[ARTICLE], ARTICLE]
    search = ("zero", "web_search", {"query": "行星 北京"})
    r.model.replies = [
        tools(search, continuation=opaque),
        tools(search if duplicate else ("zero", "web_fetch", {"target": "hit1"})),
        "周五看得到",
    ]
    run(r, PRIMARY + " 并核对原文")
    assert len(r.model.calls[1]["messages"]) == 1
    assert "previous_observations" in str(r.model.calls[1]["messages"])
    assert result(r.model.calls[2], "zero")["safe_code"] == ("repeated_request" if duplicate else "ok")
    assert len(r.web.calls) == 2 - int(duplicate)
