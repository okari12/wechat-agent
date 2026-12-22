"""Public diagnosis is a projection of business steps and receipts, never a trace dump."""

import json

from wechat_agent.v3.activity import diagnostics
from wechat_agent.v3.app import Message

from . import native_support as sample
from .native_support import names, run
from .support import ALICE, ROOM, deliver


def question(r, key="q", *, actor=ALICE, scope=ROOM, **kw):
    return r.app.receive(scope, Message(key, actor, "？", r.now[0], **kw))


def followup(r, key="q", *, actor=ALICE, scope=ROOM, reply_to="", answer="我再跟你说说刚才的情况。", marks="？"):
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


def issue(r):
    r.model.replies = [sample.FETCH, "没有读到"]
    r.web.pages = [sample.WALL]
    rid = run(r, f"读 {sample.LINK}")
    return rid, deliver(r)


def data(r, rid):
    with r.app.store.read() as db:
        return diagnostics.summary(db, db.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone())


def test_on_demand_summary_is_projected_without_parameter_or_credential_leak(trial):
    trial.web.search_with_attempts = lambda *a, **k: (
        [sample.ARTICLE],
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
    trial.model.replies = [sample.FETCH, sample.SEARCH, "已查到"]
    trial.web.pages = [sample.WALL]
    rid = run(trial, sample.READ_OR_SEARCH)
    deliver(trial)
    info = data(trial, rid)
    assert "上游" not in str(info) and "private" not in str(info) and "北京" not in str(info)
    assert info["status"] == "partial" and info["delivery"] == {"state": "confirmed"}
    attempts = info["steps"][-1]["provider_attempts"]
    assert [i["provider"] for i in attempts] == ["twitterapi_io", "tavily", "unknown"]
    context = followup(trial, marks="？？？", answer="第一次没通，换了个来源才找到。")
    assert "private" not in str(context) and not trial.app.delivery.claim(ROOM, "desk")
    assert "upstream_503" in str(context["last_issue"]) and "access_wall" in str(context["last_issue"])
    assert len(trial.model.calls) == 4 and len(trial.web.calls) == 1
    trial.model.replies = ["收到"]
    run(trial, "换个说法呢", "second")
    assert "last_issue" in str(trial.model.calls[-1]) and "private" not in str(trial.model.calls[-1])
    deliver(trial)
    assert "upstream_503" in str(followup(trial, "next")["last_issue"])


def test_explanation_tracks_failed_photo_request_without_old_video_or_echo(trial):
    trial.model.replies = ["刚发的视频", sample.FETCH, "没找到图片。"]
    run(trial, "找一个视频", "old")
    deliver(trial)
    trial.web.pages = [sample.WALL]
    goal = "发三张不同品种的奶家人照片"
    rid = run(trial, goal + " " + sample.LINK, "photos")
    deliver(trial)
    trial.now[0] += 33_791
    info = status_view(trial, "为什么没完成？", "detail")
    assert goal in info["objective"] and sample.LINK not in str(info) and "private=" not in str(info)
    trial.now[0] += 569_182
    prompt = followup(trial, "again")
    assert goal in prompt["last_activity"]["objective"]
    assert prompt["last_issue"]["run_ref"] == data(trial, rid)["run_ref"]
    assert "视频" not in str(prompt) and "turns" not in prompt
    trial.now[0] += 300_000
    trial.model.replies = ["你想问哪次？"]
    assert trial.app.work_one() is None
    latest = question(trial, "late", addressed=True)
    assert trial.app.work_one() == latest
    after = json.loads(trial.model.calls[-1]["messages"][0]["content"])
    assert not after.get("turns") and not after.get("last_issue")


def test_late_addressed_followup_uses_task_record_not_expired_fresh_diagnostic(trial):
    issue(trial)
    trial.now[0] += 540_000
    data = status_view(trial, "刚才为什么没读到？", "explain")
    assert data["historical"] and data["objective"].startswith("读")
    prompt = json.loads(trial.model.calls[-1]["messages"][0]["content"])
    assert not prompt["turns"] and "last_issue" not in prompt
