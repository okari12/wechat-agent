"""Runtime invariants using real queue handoff and controllable clocks."""

import json
from dataclasses import replace

import pytest

from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.execution.tools import REMOTE_READ, State, Tool, Toolset, schema
from wechat_agent.v3.host import catalog
from wechat_agent.v3.persistence.runtime import NATIVE_LEASE_MS, check_lease, claim_run
from wechat_agent.v3.policy import quota

from .native_support import ARTICLE, FETCH, LINK, names, receive, run, tools
from .support import ALICE, ROOM, deliver, failed_delivery


class Crash(BaseException):
    pass


def crash(*args, **kwargs):
    raise Crash()


def test_synthetic_tool_binds_by_declaration_and_resumes_without_replaying_the_request(trial):
    r = trial
    calls = []

    def assemble(turn, request, actions):
        session = catalog.assemble(turn, request, actions)
        progress = {"next": 0}

        def compute(args, timeout):
            calls.append((progress["next"], args, timeout))
            if progress["next"] == 0:
                progress["next"] = 1
                return {"safe_code": "upstream_503"}
            return {"safe_code": "ok", "value": 42}

        def custom(observations):
            yield Tool(schema("synthetic", "仅测试", {}), compute, REMOTE_READ)

        binding = State("calc", progress.copy, progress.update)
        return replace(session, tools=Toolset([custom], states=[binding]))

    r.app.runner = replace(r.app.runner, assemble=assemble)
    r.model.replies = [tools(("a", "synthetic", {})), "结果是42"]
    rid = receive(r)
    assert r.app.work_one(lane="chat") == rid
    assert not calls and names(r.model.calls[0]) == {"synthetic"}
    assert r.app.work_one(lane="share") == rid
    r.now[0] += 599
    assert not r.app.work_one()
    r.app.close()
    r.app = r.reopen()
    r.app.runner = replace(r.app.runner, assemble=assemble)
    r.now[0] += 1
    assert r.app.work_one(lane="share") == rid
    assert [c[0] for c in calls] == [0, 1]
    assert len(r.model.calls) == 2
    material = json.loads(r.model.calls[1]["messages"][0]["content"])
    assert material["previous_observations"][0]["result"]["value"] == 42
    assert deliver(r).text == "结果是42"
    assert r.app.status(ROOM, ALICE, rid)["attempts"] == 1


def test_forged_second_call_prevents_every_operation_in_batch(trial):
    r = trial
    r.model.replies = [tools(("a", "web_fetch", {"target": "link1"}), ("b", "fake", {}))]
    rid = run(r, "读 " + LINK)
    assert not r.web.calls and r.app.status(ROOM, ALICE, rid)["reason"] == "invalid_output"


def test_resume_with_a_withdrawn_offering_cannot_invoke_it(trial):
    r = trial
    r.model.replies = [FETCH]
    rid = receive(r, "读 " + LINK)
    assert r.app.work_one(lane="chat") == rid

    def drop(*args):
        view = catalog.assemble(*args)
        return replace(view, tools=Toolset([]))

    r.app.runner = replace(r.app.runner, assemble=drop)
    assert r.app.work_one(lane="share") == rid
    assert not r.web.calls and r.app.status(ROOM, ALICE, rid)["reason"] == "service_unavailable"


def test_unknown_external_call_is_recovered_before_deadline_and_never_replayed(trial):
    r = trial
    r.web.pages = [crash, ARTICLE]
    r.model.replies = [FETCH, "我没收到结果，不再重试。", "我没收到结果，不再重试。"]
    rid = receive(r, "读一下 " + LINK)
    with pytest.raises(Crash):
        r.app.work_one()
    r.app.close()
    r.app = r.reopen()
    r.now[0] += NATIVE_LEASE_MS - 1
    assert not r.app.work_one()
    r.now[0] += 1
    assert r.app.work_one() == rid
    assert "result_unknown" in str(r.model.calls[-1])
    assert deliver(r).text == "我没收到结果，不再重试。" and len(r.web.calls) == 1
    assert not r.app.delivery.claim(ROOM, "desk")


def test_unknown_model_charge_is_not_reissued_after_worker_crash(trial):
    r = trial
    r.model.replies = [crash, "多余调用"]
    rid = receive(r)
    with pytest.raises(Crash):
        r.app.work_one()
    r.now[0] += NATIVE_LEASE_MS
    assert r.app.work_one() == rid and len(r.model.calls) == 1
    failed_delivery(r, "result_unknown")


def test_expired_owner_cannot_renew_or_submit_under_new_lease(trial):
    r = trial
    receive(r)
    with r.app.store.write() as db:
        old = claim_run(db, r.now[0])
        r.now[0] += NATIVE_LEASE_MS
        new = claim_run(db, r.now[0])
        assert old["id"] == new["id"] and old["lease"] != new["lease"]
        assert old["read"]["started"] == new["read"]["started"]
        with pytest.raises(Rejected, match="lease_lost"):
            check_lease(db, old, r.now[0])


def test_progress_renews_ownership_without_shortening_or_extending_task_budget(trial):
    r = trial

    def advance(value, seconds):
        def next_step():
            r.now[0] += seconds * 1000
            return value

        return next_step

    r.model.replies = [advance(FETCH, 29), advance("周五", 20)]
    r.web.pages = [advance(ARTICLE, 12)]
    run(r, "阅读 " + LINK)
    assert "周五" in deliver(r).text
    assert r.model.calls[1]["timeout_s"] == 30


def test_read_and_answer_use_two_calls_without_an_auxiliary_reviewer(trial):
    r = trial
    r.app.set_web(ROOM, enabled=True, search=True)
    with r.app.store.write() as db:
        config = quota.limits(db, ROOM.key, r.app.budget)
        quota.configure(db, ROOM.key, r.app.budget, **dict(config, max_calls=2))
    r.model.replies = [FETCH, "行星周五可见。"]
    r.web.pages = [ARTICLE]
    rid = run(r, "读 " + LINK)
    assert len(r.web.calls) == 1 and not names(r.model.calls[-1])
    assert ARTICLE.text in str(r.model.calls[-1])
    assert r.app.status(ROOM, ALICE, rid)["model_calls"] == 2
    assert deliver(r).text == "行星周五可见。"


def test_crash_after_model_billing_before_batch_save_cannot_replay_model_or_tool(trial, monkeypatch):
    from wechat_agent.v3.execution import steps

    r = trial
    r.model.replies = [FETCH, "不该再次计费"]
    rid = receive(r, "读一下 " + LINK)
    with monkeypatch.context() as patch:
        patch.setattr(steps, "accept", crash)
        with pytest.raises(Crash):
            r.app.work_one()
    r.now[0] += NATIVE_LEASE_MS
    assert r.app.work_one() == rid and len(r.model.calls) == 1
    failed_delivery(r, "result_unknown")
    assert not r.web.calls


def test_amendment_gets_a_new_exchange_even_while_previous_generation_is_charged(trial):
    from wechat_agent.v3.app import Message

    r = trial
    rid = receive(r, "原问题")

    def amend():
        assert r.app.amend(ROOM, rid, 1, Message("fixed", ALICE, "改问周几", r.now[0], True)) == 2
        assert r.app.work_one() == rid
        return "旧答案"

    r.model.replies = [amend, "今天周五"]
    assert r.app.work_one() == rid
    assert deliver(r).text == "今天周五"
    assert len(r.model.calls) == 2 and not r.app.delivery.claim(ROOM, "desk")
    with r.app.store.read() as db:
        assert db.execute("SELECT count(*) FROM model_usage WHERE run=?", (rid,)).fetchone()[0] == 2
        assert not db.execute("SELECT * FROM pending_exchanges").fetchall()


@pytest.mark.parametrize("outcome", ["recover", "cancel", "revoke", "both_wait", "slow"])
def test_independent_second_read_runs_during_backoff_but_results_keep_model_order(trial, outcome):
    r = trial
    other = "https://elsewhere.example.net/b"
    b = replace(ARTICLE, url=other, text="乙文周六")
    retry = replace(ARTICLE, status="restricted", text="", safe_code="rate_limited")

    def second():
        if outcome == "slow":
            r.now[0] += 6400
        return replace(retry, url=other, safe_code="upstream_503") if outcome == "both_wait" else b

    r.web.pages = [retry, second, ARTICLE, b]
    r.model.replies = [
        tools(("first", "web_fetch", {"target": "link1"}), ("second", "web_fetch", {"target": "link2"})),
        "甲文是周五，乙文是周六。",
    ]
    rid = run(r, f"帮忙读一下两篇 {LINK} {other}")
    if outcome != "slow":
        assert len(r.web.calls) == 2 and len(r.model.calls) == 1
        assert not r.app.delivery.claim(ROOM, "desk")
        with r.app.store.read() as db:
            data = json.loads(
                db.execute("SELECT checkpoint FROM read_runs WHERE run=?", (rid,)).fetchone()[0]
            )
            assert not data["observed"] and len(data["pending"]) == 2
        r.app.close()
        r.app = r.reopen()
        if outcome == "cancel":
            assert r.app.cancel(ROOM, ALICE, rid)
        if outcome == "revoke":
            r.app.grant(ROOM, ALICE, set())
        r.now[0] += 5200
        r.app.work_one()
        if outcome in ("cancel", "revoke"):
            assert not r.app.delivery.claim(ROOM, "desk") and len(r.web.calls) == 2
            return
        args = json.loads(r.model.calls[-1]["messages"][0]["content"])
        materials = [o["result"] for o in args["previous_observations"]]
    else:
        materials = [json.loads(m["content"]) for m in r.model.calls[-1]["messages"] if m["role"] == "tool"]
    assert [m["ref"] for m in materials] == ["link1", "link2"]
    assert [m["items"][0]["text"] for m in materials] == [ARTICLE.text, b.text]
    assert [a["detail"] for a in materials[0]["attempts"]] == ["rate_limited", "ok"]
    assert len(r.web.calls) == (4 if outcome == "both_wait" else 3)
    assert len(r.model.calls) == 2 and "周六" in deliver(r).text
    assert r.app.status(ROOM, ALICE, rid)["model_calls"] == 2


@pytest.mark.parametrize("same_domain", [True, False])
def test_only_same_site_waits_for_throttled_read(trial, same_domain):
    r = trial
    other = "https://other.example.org/b" if same_domain else "https://other.example.net/b"
    r.web.pages = [replace(ARTICLE, status="restricted", text="", safe_code="rate_limited")]
    r.model.replies = [
        tools(("a", "web_fetch", {"target": "link1"}), ("b", "web_fetch", {"target": "link2"}))
    ]
    r.web.pages.append(replace(ARTICLE, url=other))
    rid = run(r, f"读下这两篇 {LINK} {other}")
    assert [c[1] for c in r.web.calls] == ([LINK] if same_domain else [LINK, other])
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "waiting_read"
