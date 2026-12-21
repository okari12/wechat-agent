"""Full function/hosted distinction with a mock SSE transport. The user context stays local."""

import json
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest

from evals.v3.hosted import SearchProbe
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.hosted.providers import NativeRead, provider_for

from .native_support import names, run
from .support import failed_delivery
from .test_diagnostics import followup
from .test_native_protocol import CALL, SEARCH, sse

PROFILE = NativeRead("responses", "sample", True, True, "fixture")
REQUEST = "请用模型自带的搜索 杭州 天气，群里的秘密原话不可公开"
QUERY = "杭州 天气"
HIT = dict(
    SEARCH,
    action={
        "type": "search",
        "queries": [QUERY],
        "sources": [
            {"type": "url", "url": url}
            for url in (
                "https://news.example/1",
                "https://news.example/2?token=hidden",
                "http://127.0.0.1",
                "https://private.local/1",
                "https://user:pass@news.example",
                "https://news.example/1",
            )
        ],
    },
)
MESSAGE = {
    "type": "message",
    "id": "m",
    "role": "assistant",
    "content": [{"type": "output_text", "text": "未经核验的虚构答案"}],
}


def probe(**kw):
    options = {
        "verified_connection": PROFILE.key,
        "permitted": True,
        "calls_left": 1,
        "connection": PROFILE,
        "request": REQUEST,
        "query": QUERY,
    }
    return SearchProbe.prepare(**{**options, **kw})


@pytest.mark.parametrize(
    "kw",
    [
        {"verified_connection": "different"},
        {"permitted": False},
        {"calls_left": 0},
        {"request": "模型自带搜索怎么用？"},
        {"request": "别用内置搜索 杭州 天气"},
        {"query": "秘密原话"},
        {"query": "杭州 天气 wxid_test"},
        {"connection": NativeRead("chat", "sample")},
    ],
)
def test_hosted_search_has_no_implicit_permission_or_model_name_capability(kw):
    with pytest.raises(Rejected):
        probe(**kw)


@pytest.mark.parametrize(
    "variant",
    [
        "success",
        "no_url",
        "missing_event",
        "two_operations",
        "failed",
        "incomplete",
        "mixed",
        "conflict",
        "wrong_query",
        "other_tool",
        "navigation",
        "no_model",
        "duplicate_query",
        "duplicate_call",
    ],
)
def test_isolated_hosted_search_accepts_only_matching_candidate_evidence(tmp_path, variant):
    plan = probe()
    calls = []
    hit = HIT
    if variant == "failed":
        hit = dict(hit, status="failed")
    if variant == "no_url":
        hit = dict(hit, action=dict(hit["action"], sources=[]))
    if variant == "wrong_query":
        hit = dict(hit, action=dict(hit["action"], queries=[QUERY, "sensitive"]))
    if variant == "duplicate_query":
        hit = dict(hit, action=dict(hit["action"], queries=[QUERY, QUERY]))
    if variant == "other_tool":
        hit = {"type": "image_generation_call", "id": "h", "status": "completed", "result": "ignored"}
    if variant == "navigation":
        hit = dict(hit, action=dict(hit["action"], type="open_page"))
    items = [] if variant == "missing_event" else [hit]
    if variant == "two_operations":
        items.append(dict(HIT, id="second"))
    if variant == "duplicate_call":
        items.append(hit)
    if variant == "mixed":
        items.append(CALL)

    def respond(req):
        calls.append(json.loads(req.content))
        before = [dict(HIT, status="failed")] if variant == "conflict" else [*items]
        return sse(
            *before,
            output=[*items, MESSAGE],
            finish=variant != "incomplete",
            model=None if variant == "no_model" else "sample",
        )

    with closing(provider_for(SimpleNamespace(codex_auth=tmp_path / "absent", model="sample"))) as provider:
        provider._client.close()
        provider._client = httpx.Client(transport=httpx.MockTransport(respond))
        result = provider._send_sse({}, plan.body(), 3)
    (body,) = calls
    assert body["tools"] == [{"type": "web_search"}] and body["max_tool_calls"] == 1
    assert not body["parallel_tool_calls"] and not body["store"] and body["tool_choice"] == "required"
    assert body["include"] == ["web_search_call.action.sources"]
    assert body["input"] == [{"role": "user", "content": [{"type": "input_text", "text": QUERY}]}]
    assert "秘密" not in str(body) and "previous_response_id" not in body
    assert QUERY not in repr(plan)
    code, urls = plan.inspect(result)
    assert code == {"success": "ok", "no_url": "empty_result"}.get(variant, "result_unknown")
    assert urls == (("https://news.example/1",) if variant == "success" else ())
    assert "hidden" not in repr(result.hosted_calls) and QUERY not in repr(result.hosted_calls)


@pytest.mark.parametrize(
    "request_text", ["只用内置搜索查一下 杭州 天气", "请用你自带的搜索查杭州天气", REQUEST]
)
def test_unverified_hosted_search_cannot_be_redirected_and_question_works(trial, request_text):
    r = trial
    run(r, request_text)
    failed_delivery(r, "hosted_unverified")
    assert not r.model.calls
    assert "hosted_unverified" in str(followup(r)["last_issue"])
    assert not r.web.calls and len(r.model.calls) == 1


def test_discussing_native_search_never_starts_it(trial):
    r = trial
    r.model.replies = ["这条连接还没开通内置搜索。"]
    run(r, "你支持模型自带的搜索吗？")
    assert not r.web.calls and "web_search" not in names(r.model.calls[0])
