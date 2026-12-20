"""Public diagnosis is a projection of business steps and receipts, never a trace dump."""

from wechat_agent.v3 import diagnostics
from wechat_agent.v3.app import Message, Scope

from .native_support import ARTICLE, FETCH, LINK, READ_OR_SEARCH, SEARCH, WALL, run
from .support import ALICE, ROOM, deliver


def question(r, key="q", *, actor=ALICE, scope=ROOM, **kw):
    return r.app.receive(scope, Message(key, actor, "？", r.now[0], **kw))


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
    assert question(r) == r.app.work_one()
    reply = deliver(r).text
    assert "503" in reply and "登录" in reply and "private" not in reply
    assert len(r.model.calls) == 3 and len(r.web.calls) == 1
    r.model.replies = ["收到"]
    run(r, "换个说法呢", "second")
    assert "last_issue" in str(r.model.calls[-1]) and "private" not in str(r.model.calls[-1])
    deliver(r)
    assert question(r, "next") is None


def test_cross_subject_and_explicit_reference_only_shows_public_delivery(trial):
    r = trial
    other = Scope("account", "group", "d")
    r.app.configure(other, enabled=True)
    r.app.grant(ROOM, "bob", {"history.read"})
    _, packet = issue(r)
    assert question(r, actor="bob") is None
    assert question(r, scope=other) is None
    assert question(r, "quote_input", actor="bob", reply_to="request") is None
    assert question(r, "quote_out", actor="bob", reply_to=packet.item) == r.app.work_one()
    text = deliver(r).text
    assert "回执" in text and "登录" not in text and "访问" not in text
    assert len(r.model.calls) == 2


def test_repeated_question_uses_original_expiry_and_stops_at_reset(trial):
    r = trial
    rid, _ = issue(r)
    r.now[0] += 100000
    for key in ("q1", "q2"):
        assert question(r, key) == r.app.work_one()
        assert "登录" in deliver(r).text
        r.now[0] += 100000
    assert question(r, "q3") is None and len(r.model.calls) == 2
    with r.app.store.read() as db:
        assert [tuple(row) for row in db.execute("SELECT DISTINCT source FROM diagnostic_refs")] == [(rid,)]


def test_unknown_delivery_does_not_become_failure_or_resend(trial):
    r = trial
    r.model.replies = ["收到"]
    rid = run(r)
    packet = deliver(r, "uncertain")
    assert data(r, rid)["delivery"] == {"state": "uncertain", "failed_reason": "delivery_uncertain"}
    assert question(r) == r.app.work_one()
    assert "没有重复发送" in deliver(r).text
    assert not r.app.delivery.claim(ROOM, "desk") and len(r.model.calls) == 1
    assert r.app.delivery.receipt(ROOM, "desk", packet.attempt, "confirmed") == "confirmed"
    assert data(r, rid)["delivery"] == {"state": "confirmed"} and not question(r, "after_receipt")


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
    assert data(r, old)["delivery"]["state"] == "uncertain" and question(r) is None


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
            r.app.grant(ROOM, ALICE, {"history.read"})
        r.model.replies = [SEARCH]
        rid = run(r, "搜索 北京 行星", f"t{i}")
        assert r.app.status(ROOM, ALICE, rid)["reason"] == expected
        deliver(r)
        assert question(r, f"q{i}") == r.app.work_one()
        assert "管理员" in deliver(r).text
        assert len(r.model.calls) == i + 1 and not r.web.calls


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
    run(r, "刚才怎么查的？", key="follow")
    text = deliver(r).text
    assert "X 官方接口" in text and "503" in text and "Tavily" in text
    assert "private" not in text and len(r.model.calls) == 2
    assert question(r) == r.app.work_one()
    assert "503" in deliver(r).text


def test_closed_feature_discloses_only_its_public_name_and_next_action(trial):
    r = trial
    r.app.set_web(ROOM, enabled=False)
    r.model.replies = [SEARCH]
    rid = run(r, "搜索 行星 北京")
    response = deliver(r)
    assert "公开搜索" in response.text and "管理员" in response.text
    info = data(r, rid)
    assert info["missing_requirements"] == ["公开搜索"]
    assert "web.search" not in str(info)
    assert question(r) == r.app.work_one()
    assert "公开搜索" in deliver(r).text
    r.app.grant(ROOM, "bob", {"history.read"})
    assert question(r, "other", actor="bob", reply_to=response.item) == r.app.work_one()
    assert "公开搜索" not in deliver(r).text
