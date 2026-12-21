"""A verified hosted tool discovers candidates. It can never bill twice or answer without a primary read."""

import json
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from wechat_agent.types import HostedCall, LLMResponse
from wechat_agent.v3.app import Message
from wechat_agent.v3.hosted.port import VerifiedSearch
from wechat_agent.v3.hosted.providers import provider_for
from wechat_agent.v3.persistence.runtime import NATIVE_LEASE_MS
from wechat_agent.v3.policy import quota
from wechat_agent.v3.policy.metering import Rates
from wechat_agent.v3.web.reader import Page

from .native_support import attachment_limit, names, receive, result, run, tools
from .support import ALICE, ROOM, deliver, failed_delivery
from .test_diagnostics import data, followup
from .test_hosted_contract import HIT, MESSAGE, PROFILE, QUERY, REQUEST
from .test_native_protocol import sse
from .test_task_runtime import Crash

SOURCE = Page("ok", "https://news.example/1", "杭州天气预报", "杭州周日有雨，气温18度。")
CALL = HostedCall(
    "search_event", "web_search", "completed", (SOURCE.url,), operation="search", queries=(QUERY,)
)
RESPONSE = LLMResponse(
    "虚构的天气是60度。",
    input_tokens=81,
    output_tokens=19,
    raw_model=PROFILE.model,
    usage_reported=True,
    hosted_calls=(CALL,),
)
RATES = Rates("sample", 2, 1, 10)
FEE = 1000
FIND = tools(("candidates", "web_search", {"query": QUERY}))
OPEN = tools(("article", "web_fetch", {"target": "hit1"}))


def inject(r, *, rates=RATES, fee=FEE, version="search-1"):
    def send(payload, timeout):
        r.paid.append((payload, timeout))
        return r.send(payload, timeout)

    service = VerifiedSearch(PROFILE.key, version, rates, fee, 4096, send)
    r.app.budget = replace(r.app.budget, rates=rates)
    r.app.native_read = replace(PROFILE, hosted=service)
    r.model.meter_model = PROFILE.model
    r.model.verified_output_limit = True


@pytest.fixture
def hosted(trial):
    r = trial
    r.paid = []
    r.send = lambda *args: RESPONSE
    inject(r)
    r.app.set_skill(ROOM, "hosted_search", enabled=True)
    r.web.read_scoped = lambda url, host, timeout_s: r.web.read(url, host=host, timeout_s=timeout_s)
    r.web.pages = [SOURCE]
    return r


def usage(r):
    with r.app.store.read() as db:
        return [dict(row) for row in db.execute("SELECT * FROM model_usage WHERE stage='hosted_search'")]


def test_mock_responses_to_candidate_to_html_to_receipt_has_one_metered_request(hosted, tmp_path):
    r = hosted
    r.app.receive(ROOM, Message("old", "other", "旁听里的私人问题", r.now[0] - 50))
    received = []

    def respond(req):
        received.append(json.loads(req.content))
        return sse(HIT, output=[HIT, MESSAGE], model=PROFILE.model)

    args = SimpleNamespace(codex_auth=tmp_path / "absent", model=PROFILE.model)
    with closing(provider_for(args)) as adapter:
        adapter._client.close()
        adapter._client = httpx.Client(transport=httpx.MockTransport(respond))
        r.send = lambda payload, timeout: adapter._send_sse({}, payload, timeout)
        r.model.replies = [FIND, OPEN, "杭州周日有雨，气温18度。\n[参考来源]"]
        rid = run(r, REQUEST)
    assert "web_search" in names(r.model.calls[0]) and "web_fetch" in names(r.model.calls[1])
    assert all("web_search" not in names(c) for c in r.model.calls[1:])
    (body,) = received
    assert body["input"] == [{"role": "user", "content": [{"type": "input_text", "text": QUERY}]}]
    assert body["max_tool_calls"] == 1 and not body["store"] and not body["parallel_tool_calls"]
    assert "群里" not in str(body) and "旁听里的私人问题" not in str(r.model.calls)
    candidates = result(r.model.calls[1], "candidates")
    assert candidates["safe_code"] == "ok" and "items" not in candidates
    assert candidates["candidates"] == [{"ref": "hit1", "source": "news.example"}]
    assert "虚构" not in str(r.model.calls) and "hidden" not in str(candidates)
    assert result(r.model.calls[2], "article")["items"][0]["text"] == SOURCE.text
    assert r.web.calls == [("read", SOURCE.url, {"host": "news.example", "timeout_s": 15})]
    text = deliver(r).text
    assert SOURCE.url in text and "18度" in text and not r.app.delivery.claim(ROOM, "desk")
    status = r.app.status(ROOM, ALICE, rid)
    assert status["model_calls"] == 4 and status["delivery"] == ["confirmed"]
    (ticket,) = usage(r)
    assert ticket["state"] == "settled" and ticket["reserved"] == 4096 * 2 + 512 * 10 + FEE
    assert ticket["nano"] == ticket["inputs"] * 2 - ticket["cached"] + ticket["outputs"] * 10 + FEE


@pytest.mark.parametrize(
    "error",
    ["timeout", "mixed", "wrong_terms", "no_usage", "over_input", "over_output", "wrong_model", "empty"],
)
def test_no_retry_or_fallback_even_if_provider_may_have_been_paid(hosted, error):
    r = hosted

    def send(*_):
        if error == "timeout":
            raise TimeoutError("private traceback sentinel")
        if error == "mixed":
            return replace(RESPONSE, hosted_calls=(CALL, CALL))
        if error == "wrong_terms":
            return replace(RESPONSE, hosted_calls=(replace(CALL, queries=("群里的秘密",)),))
        if error == "empty":
            return replace(RESPONSE, hosted_calls=(replace(CALL, sources=()),))
        if error == "over_input":
            return replace(RESPONSE, input_tokens=4097)
        if error == "over_output":
            return replace(RESPONSE, output_tokens=513)
        if error == "wrong_model":
            return replace(RESPONSE, raw_model="other")
        return replace(RESPONSE, usage_reported=False)

    r.send = send
    r.model.replies = [FIND, "模型内置搜索这次没给出可用来源。"]
    rid = run(r, REQUEST)
    assert len(r.paid) == 1 and not r.web.calls
    assert names(r.model.calls[1]) <= {"attach"} and attachment_limit(r.model.calls[1]) == 0
    info = data(r, rid)
    assert info["steps"][0]["provider_attempts"][0]["provider"] == "hosted"
    text = deliver(r).text
    assert "模型内置搜索" in text and "60度" not in text and "private" not in str(info)
    (ticket,) = usage(r)
    assert ticket["state"] == ("settled" if error == "empty" else "uncertain")
    if error != "empty":
        assert ticket["reserved"] == 14312 and ticket["nano"] == 0
        assert "hosted" in str(followup(r)["last_issue"])
        assert len(r.paid) == 1


@pytest.mark.parametrize(
    "condition",
    ["off", "no_read", "no_search", "quota", "cost", "no_prices", "endpoint_changed", "missing_scoped"],
)
def test_connection_group_rights_and_cost_apply_before_dispatch(hosted, condition):
    r = hosted
    if condition == "off":
        r.app.set_skill(ROOM, "hosted_search", enabled=False)
    elif condition in ("no_read", "no_search"):
        r.app.grant(ROOM, ALICE, set(), denied={"links.read" if condition == "no_read" else "web.search"})
    elif condition == "quota":
        with r.app.store.write() as db:
            cfg = quota.limits(db, ROOM.key, r.app.budget)
            quota.configure(db, ROOM.key, r.app.budget, **dict(cfg, daily_calls=3))
    elif condition == "cost":
        inject(r, rates=replace(RATES, scope_daily_nano=400000), fee=390000)
    elif condition == "no_prices":
        r.app.budget = replace(r.app.budget, rates=Rates())
    elif condition == "missing_scoped":
        r.web.read_scoped = None
    if condition == "endpoint_changed":
        rid = receive(r, REQUEST)
        inject(r, version="updated-connection")
        assert r.app.work_one() == rid
    else:
        r.model.replies = [FIND, "我已经查完了。"]
        run(r, REQUEST)
    assert not r.web.calls and not r.paid and not usage(r)
    if condition in ("cost", "quota"):
        failed_delivery(r, "turn_budget")


@pytest.mark.parametrize("kind", ["before_return", "after_return", "after_checkpoint", "changed"])
def test_restart_never_repeats_a_hosted_call(hosted, monkeypatch, kind):
    from wechat_agent.v3.execution import steps
    from wechat_agent.v3.execution.task import Task

    r = hosted
    rid = receive(r, REQUEST)
    r.model.replies = [FIND]
    original = steps._run
    save = Task.save

    def die(*args):
        raise Crash()

    def before_checkpoint(task, op):
        original(task, op)
        raise Crash()

    def after_checkpoint(task, *args, **kwargs):
        save(task, *args, **kwargs)
        if kwargs.get("recorded"):
            raise Crash()

    with monkeypatch.context() as m:
        if kind == "before_return":
            m.setattr(r, "send", die)
        elif kind == "after_return":
            m.setattr(steps, "_run", before_checkpoint)
        else:
            m.setattr(Task, "save", after_checkpoint)
        with pytest.raises(Crash):
            r.app.work_one()
    assert len(r.paid) == 1
    profile, budget = r.app.native_read, r.app.budget
    r.app.close()
    r.now[0] += NATIVE_LEASE_MS
    r.app = r.reopen(profile)
    r.app.budget = budget
    if kind == "changed":
        inject(r, version="network-2")
    r.model.replies = [OPEN, "气温18度。\n[参考来源]"] if kind == "after_checkpoint" else ["计费还挂着，先不再查了。"]
    assert r.app.work_one() == rid
    assert len(r.paid) == 1 and len(usage(r)) == 1
    if kind == "after_checkpoint":
        assert usage(r)[0]["state"] == "settled" and SOURCE.url in deliver(r).text
        assert len(r.web.calls) == 1
    elif kind != "changed":
        assert not r.web.calls and "计费" in deliver(r).text
        assert usage(r)[0]["state"] == ("uncertain" if kind == "before_return" else "settled")
    else:
        assert not r.web.calls


@pytest.mark.parametrize("kind", ["no_fetch", "wall", "redirect"])
def test_candidate_only_or_scope_change_is_never_accepted_as_evidence(hosted, kind):
    r = hosted
    if kind == "wall":
        r.web.pages = [replace(SOURCE, status="login_required")]
    if kind == "redirect":
        r.web.pages = [replace(SOURCE, url="https://elsewhere.example/news")]
    r.model.replies = [FIND, *([OPEN] if kind != "no_fetch" else []), "能从这条候选直接推断吗？", "我没读到可核实的天气。"]
    run(r, REQUEST)
    if kind == "redirect":
        failed_delivery(r, "search_scope_unavailable")
    else:
        assert deliver(r).text == "我没读到可核实的天气。"
    assert len(r.paid) == 1 and len(usage(r)) == 1
    assert not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize(
    "qualification,expected",
    [
        ("先告诉我多少钱，等我确认再查", "条件"),
        ("先问我，别扣费", "条件"),
        ("仅当免费时才执行", "条件"),
        ("等我同意再查", "条件"),
        ("wait for confirmation", "条件"),
        ("排除推特", "网站范围"),
        ("只看 X 上的", "网站范围"),
        ("只在气象局官网查", "网站范围"),
        ("仅限本站", "网站范围"),
    ],
)
def test_payment_and_site_constraints_apply_to_the_whole_request(hosted, qualification, expected):
    r = hosted
    r.model.replies = [FIND, OPEN, "查到了60度。"]
    run(r, "请用模型自带的搜索 杭州 天气，" + qualification)
    assert not r.paid and not r.web.calls and not usage(r)
    failed_delivery(r, "hosted_confirmation" if expected == "条件" else "search_scope_unavailable")


def test_overage_hold_and_suspension_outlive_worker_and_rate_changes(hosted):
    r = hosted
    r.send = lambda *_: replace(RESPONSE, input_tokens=8192)
    r.model.replies = [FIND, "计费不明，我先停下。"]
    run(r, REQUEST)
    assert "hosted_meter_anomaly" in str(r.model.calls[-1])
    assert deliver(r).text == "计费不明，我先停下。"
    (ticket,) = usage(r)
    assert ticket["state"] == "uncertain" and ticket["reserved"] == 8192 * 2 + 19 * 10 + FEE
    assert ticket["inputs"] == 8192 and ticket["outputs"] == 19
    profile, budget = r.app.native_read, r.app.budget
    r.app.close()
    r.app = r.reopen(profile)
    r.app.budget = budget
    inject(r, fee=FEE + 1)
    r.send = lambda *_: RESPONSE
    r.model.replies = [FIND, "已经查到60度了"]
    run(r, REQUEST, "suspended")
    failed_delivery(r, "hosted_suspended")
    assert len(r.paid) == len(usage(r)) == 1
    inject(r, version="new-attestation")
    r.model.replies = [FIND, OPEN, "杭州18度。"]
    run(r, REQUEST, "reverified")
    assert "18度" in deliver(r).text and len(r.paid) == len(usage(r)) == 2


def test_page_description_is_not_primary_evidence(hosted):
    r = hosted
    r.web.pages = [replace(SOURCE, status="partial", text="网页摘要称60度，正文为空。")]
    r.model.replies = [FIND, OPEN, "今天60度。", "搜索只给了摘要，正文还得核实。"]
    run(r, REQUEST)
    assert all("网页摘要称" not in str(c) for c in r.model.calls)
    text = deliver(r).text
    assert "60度" not in text and "正文" in text and len(r.paid) == 1
