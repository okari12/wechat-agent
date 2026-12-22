"""Public diagnosis is a projection of business steps and receipts, never a trace dump."""

import json
from dataclasses import replace

from wechat_agent.v3.activity import diagnostics
from wechat_agent.v3.app import Message, Scope

from .native_support import (
    ARTICLE,
    FETCH,
    LINK,
    READ_OR_SEARCH,
    SEARCH,
    WALL,
    names,
    result,
    run,
)
from .support import ALICE, ROOM, deliver


def question(r, key="q", *, actor=ALICE, scope=ROOM, **kw):
    return r.app.receive(scope, Message(key, actor, "？", r.now[0], **kw))


def followup(
    r, key="q", *, actor=ALICE, scope=ROOM, reply_to="", answer="我再跟你说说刚才的情况。", marks="？"
):
    """Exercise real model admission, visibility and delivery with a scripted persona."""
    before = len(r.model.calls)
    r.model.replies = [answer]
    rid = r.app.receive(scope, Message(key, actor, marks, r.now[0], reply_to=reply_to))
    assert rid and r.app.work_one() == rid
    assert len(r.model.calls) == before + 1
    call = r.model.calls[-1]
    assert not names(call)
    prompt = json.loads(call["messages"][0]["content"])
    assert prompt["request"] == marks and "style" in prompt
    assert deliver(r, scope=scope).text == answer
    return prompt


def status_view(r, message, key, actor=ALICE, *, reply_to=""):
    """The text is the agent's. Inspect the factual projection supplied to it separately."""
    reply = "我拿到的是上一回的记录，没再执行。"
    r.model.replies = [reply]
    rid = r.app.receive(ROOM, Message(key, actor, message, r.now[0], True, reply_to=reply_to))
    r.now[0] += r.app.merge_ms
    assert rid and r.app.work_one() == rid
    assert deliver(r).text == reply
    return json.loads(r.model.calls[-1]["messages"][0]["content"]).get("last_activity", {})


def test_addressed_question_after_success_sees_the_last_confirmed_turn(trial):
    r = trial
    r.model.replies = ["先去西门。", "我说的是图书馆西门。"]
    run(r, "去哪个门？")
    assert deliver(r).text == "先去西门。"
    rid = question(r, addressed=True)
    r.now[0] += r.app.merge_ms
    assert r.app.work_one() == rid
    data = json.loads(r.model.calls[-1]["messages"][0]["content"])
    assert data["turns"] == [{"question": "去哪个门？", "answer": "先去西门。"}]
    assert "last_issue" not in data and not names(r.model.calls[-1])
    assert deliver(r).text == "我说的是图书馆西门。"


def issue(r):
    r.model.replies = [FETCH, "没有读到"]
    r.web.pages = [WALL]
    rid = run(r, f"读 {LINK}")
    return rid, deliver(r)


def data(r, rid):
    with r.app.store.read() as db:
        return diagnostics.summary(db, db.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone())


def test_on_demand_summary_is_projected_without_parameter_or_credential_leak(trial):
    r = trial
    r.web.search_with_attempts = lambda *a, **k: (
        [ARTICLE],
        [
            {
                "provider": "twitterapi_io",
                "code": "transient_error",
                "detail": "upstream_503",
                "args": "URL_private_args",
            },
            {"provider": "tavily", "code": "ok", "detail": "ok", "exception": "trace_private_stack"},
            {"provider": "http://private.host", "detail": "path_private", "code": "ok"},
        ],
    )
    r.model.replies = [FETCH, SEARCH, "已查到"]
    r.web.pages = [WALL]
    rid = run(r, READ_OR_SEARCH)
    deliver(r)
    info = data(r, rid)
    assert "上游" not in str(info) and "private" not in str(info) and "北京" not in str(info)
    assert info["status"] == "partial" and info["delivery"] == {"state": "confirmed"}
    attempts = info["steps"][-1]["provider_attempts"]
    assert [i["provider"] for i in attempts] == ["twitterapi_io", "tavily", "unknown"]
    context = followup(r, marks="？？？", answer="第一次没通，换了个来源才找到。")
    assert "private" not in str(context) and not r.app.delivery.claim(ROOM, "desk")
    assert "upstream_503" in str(context["last_issue"]) and "access_wall" in str(context["last_issue"])
    assert len(r.model.calls) == 4 and len(r.web.calls) == 1
    r.model.replies = ["收到"]
    run(r, "换个说法呢", "second")
    assert "last_issue" in str(r.model.calls[-1]) and "private" not in str(r.model.calls[-1])
    deliver(r)
    assert "upstream_503" in str(followup(r, "next")["last_issue"])


def test_cross_subject_and_explicit_reference_only_shows_public_delivery(trial):
    r = trial
    other = Scope("account", "group", "d")
    r.app.configure(other, enabled=True)
    r.app.grant(ROOM, "bob", {"history.read"})
    _, packet = issue(r)
    assert question(r, actor="bob") is None
    assert question(r, scope=other) is None
    assert question(r, "quote_input", actor="bob", reply_to="request") is None
    context = followup(r, "quote_out", actor="bob", reply_to=packet.item)
    assert context["last_activity"] == {"delivery": {"state": "confirmed"}}
    assert "last_issue" not in context and "access_wall" not in str(context)
    assert len(r.model.calls) == 3


def test_repeated_question_uses_original_expiry_and_stops_at_reset(trial):
    r = trial
    rid, _ = issue(r)
    r.now[0] += 100000
    for key in ("q1", "q2"):
        assert "access_wall" in str(followup(r, key)["last_issue"])
        r.now[0] += 100000
    assert "access_wall" in str(followup(r, "q3")["last_issue"])
    r.now[0] += 600_000
    assert question(r, "expired") is None and len(r.model.calls) == 5
    with r.app.store.read() as db:
        assert [tuple(row) for row in db.execute("SELECT DISTINCT source FROM diagnostic_refs")] == [(rid,)]


def test_unknown_delivery_does_not_become_failure_or_resend(trial):
    r = trial
    r.model.replies = ["收到"]
    rid = run(r)
    packet = deliver(r, "uncertain")
    assert data(r, rid)["delivery"] == {"state": "uncertain", "failed_reason": "delivery_uncertain"}
    assert followup(r)["last_issue"]["delivery"]["state"] == "uncertain"
    assert not r.app.delivery.claim(ROOM, "desk") and len(r.model.calls) == 2
    assert r.app.delivery.receipt(ROOM, "desk", packet.attempt, "confirmed") == "confirmed"
    assert data(r, rid)["delivery"] == {"state": "confirmed"}
    assert "last_issue" not in followup(r, "after_receipt")


def test_superseded_old_delivery_does_not_replace_newer_success(trial):
    r = trial
    r.model.replies = ["第一条", "第二条"]
    old = run(r)
    item = r.app.delivery.claim(ROOM, "desk")
    assert r.app.delivery.begin(ROOM, "desk", item.attempt)
    run(r, "再问", "two")
    assert deliver(r).text == "第二条"
    r.now[0] += 10
    r.app.delivery.receipt(ROOM, "desk", item.attempt, "uncertain")
    assert data(r, old)["delivery"]["state"] == "uncertain"
    context = followup(r)
    assert "last_issue" not in context and context["turns"][-1]["answer"] == "第二条"


def test_diagnostic_reference_does_not_survive_grant_or_memory_change(trial):
    r = trial
    issue(r)
    r.app.grant(ROOM, ALICE, set())
    assert not question(r)


def test_program_and_model_share_the_same_permission_reasons(trial):
    r = trial
    for i, (mode, expected) in enumerate(
        [("allowed", "service_unavailable"), ("off", "feature_disabled"), ("denied", "permission_denied")]
    ):
        r.app.web = None if mode == "allowed" else r.web
        r.app.set_web(ROOM, enabled=mode != "off", search=mode != "off")
        if mode == "denied":
            r.app.grant(ROOM, ALICE, {"history.read"}, denied={"web.search"})
        r.model.replies = [SEARCH, "这个渠道现在还用不了。"]
        rid = run(r, "搜索 北京 行星", f"t{i}")
        assert result(r.model.calls[-1], "find")["safe_code"] == expected
        assert data(r, rid)["missing_requirements"] == ["公开搜索"]
        assert "管理员" in result(r.model.calls[-1], "find")["hint"]
        assert "渠道" in deliver(r).text
        assert expected in str(followup(r, f"q{i}"))
        assert len(r.model.calls) == (i + 1) * 3 and not r.web.calls


def test_named_channel_followup_and_bounded_injection_keep_the_actual_failure(trial):
    from wechat_agent.v3.contracts import encode

    r = trial
    r.web.search_with_attempts = lambda *a, **kw: (
        [ARTICLE],
        [
            {"provider": "x_api", "detail": "upstream_503", "args": "private"},
            {"provider": "tavily", "detail": "ok", "debug": "private"},
        ],
    )
    r.model.replies = [SEARCH, "找到了"]
    rid = run(r, "请搜 行星 北京")
    deliver(r)
    summary = data(r, rid)
    assert summary["degraded"] and len(summary["steps"]) == 1
    compact = diagnostics.compact(dict(summary, steps=summary["steps"] * 12))
    assert len(encode(compact).encode()) <= 300
    assert compact["steps"][-1]["safe_code"] == "upstream_503"
    assert compact["steps"][-1]["fallback"] == "tavily"
    assert "upstream_503" in str(followup(r)["last_issue"])
    r.model.replies = ["第一次失败了，随后在另一个渠道找到了。"]
    run(r, "刚才怎么查的？", key="follow")
    assert "另一个渠道" in deliver(r).text
    assert "upstream_503" in str(r.model.calls[-1]) and "private" not in str(r.model.calls[-1])
    assert len(r.model.calls) == 4


def test_closed_feature_discloses_only_its_public_name_and_next_action(trial):
    r = trial
    r.app.set_web(ROOM, enabled=False)
    r.model.replies = [SEARCH, "公开搜索得先请管理员打开。"]
    rid = run(r, "搜索 行星 北京")
    response = deliver(r)
    assert "公开搜索" in response.text and "管理员" in response.text
    info = data(r, rid)
    assert info["missing_requirements"] == ["公开搜索"]
    assert "web.search" not in str(info)
    assert "公开搜索" in str(followup(r)["last_issue"])
    r.app.grant(ROOM, "bob", {"history.read"})
    assert "公开搜索" not in str(followup(r, "other", actor="bob", reply_to=response.item))


def test_explanation_tracks_failed_photo_request_without_old_video_or_echo(trial):
    r = trial
    r.model.replies = ["刚发的视频", FETCH, "没找到图片。"]
    run(r, "找一个视频", "old")
    deliver(r)
    r.web.pages = [WALL]
    goal = "发三张不同品种的奶家人照片"
    rid = run(r, goal + " " + LINK, "photos")
    deliver(r)
    r.now[0] += 33_791
    info = status_view(r, "为什么没完成？", "detail")
    assert goal in info["objective"] and LINK not in str(info) and "private=" not in str(info)
    r.now[0] += 569_182
    prompt = followup(r, "again")
    assert goal in prompt["last_activity"]["objective"]
    assert prompt["last_issue"]["run_ref"] == data(r, rid)["run_ref"]
    assert "视频" not in str(prompt) and "turns" not in prompt
    r.now[0] += 300_000
    r.model.replies = ["你想问哪次？"]
    assert r.app.work_one() is None
    latest = question(r, "late", addressed=True)
    assert r.app.work_one() == latest
    after = json.loads(r.model.calls[-1]["messages"][0]["content"])
    assert not after.get("turns") and not after.get("last_issue")


def test_fresh_task_supersedes_failed_objective_and_exclusion_prevents_revival(trial):
    r = trial
    issue(r)
    r.model.replies = [SEARCH, "我换了来源。"]
    r.web.pages = [[ARTICLE]]
    run(r, "查行星", "next")
    deliver(r)
    prompt = followup(r, "explain")
    assert "access_wall" not in str(prompt) and "web_search" in str(prompt)
    with r.app.store.write() as db:
        db.execute("UPDATE events SET excluded=1 WHERE s=? AND key=?", (ROOM.key, "next"))
    assert not question(r, "excluded")


def test_budget_failure_correction_and_late_question_stay_on_photo_task(trial):
    from wechat_agent.v3.policy.budget import Budget

    r = trial
    r.app.set_participation(ROOM, free=True)
    r.model.replies = ["上回的视频。"]
    run(r, "找个视频", "video")
    deliver(r)
    original = r.app.budget
    r.app.budget = Budget(window=4096, reserve=512, per_turn=2000, estimate=lambda i, p: 1120)
    r.web.pages = [[ARTICLE]]
    r.model.replies = [replace(SEARCH, input_tokens=1120, output_tokens=100)]
    goal = "发三张不同品种的奶家人照片"
    photo = run(r, goal, "photo")
    assert r.app.status(ROOM, ALICE, photo)["reason"] == "turn_budget"
    deliver(r)
    r.app.budget = original
    r.now[0] += 33_791
    assert status_view(r, "怎么了", "why")["objective"] == goal
    r.now[0] += 64_000
    correction = "让你找奶家人照片 又不是发视频"
    rid = r.app.receive(ROOM, Message("correction", ALICE, correction, r.now[0]))
    r.model.replies = ["刚才图片没取全。"]
    assert rid and r.app.work_one() == rid
    context = json.loads(r.model.calls[-1]["messages"][0]["content"])
    assert context["request"] == correction and context["last_activity"]["objective"] == goal
    assert not context.get("turns") and "budget_exhausted" in str(context["last_issue"])
    deliver(r)
    r.now[0] += 520_000
    prompt = followup(r, "explain")
    assert prompt["last_activity"]["objective"] == goal and "视频" not in str(prompt)
    r.now[0] += 32_000
    rid = r.app.receive(ROOM, Message("retry", ALICE, "照片呢", r.now[0]))
    r.model.replies = ["我接着找。"]
    assert rid and r.app.work_one() == rid
    assert goal in str(r.model.calls[-1]["messages"][0]) and not r.app.participation(ROOM)["used"]


def test_late_addressed_followup_uses_task_record_not_expired_fresh_diagnostic(trial):
    r = trial
    issue(r)
    r.now[0] += 540_000
    data = status_view(r, "刚才为什么没读到？", "explain")
    assert data["historical"] and data["objective"].startswith("读")
    prompt = json.loads(r.model.calls[-1]["messages"][0]["content"])
    assert not prompt["turns"] and "last_issue" not in prompt
