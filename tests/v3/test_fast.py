"""Same SQLite leases, synthetic model replies, a loopback synthetic device, no live account."""
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from scripts import v3_trace
from wechat_agent.v3.contracts import Message, Rejected
from wechat_agent.v3.delivery.device import Device
from wechat_agent.v3.hosted.providers import fast_for
from wechat_agent.v3.policy import quota

from .http_support import running_gateway
from .native_support import run
from .support import ALICE, ROOM, SYNTHETIC_KEY, Model, deliver
from .test_media import picture
from .test_video import movies as movies  # noqa: PLC0414
from .test_video_transport import queued as queued  # noqa: PLC0414


@pytest.fixture
def fast(trial):
    trial.app.fast_provider = model = Model()
    model.meter_model = "fast-test"
    return model


def test_optional_connection(monkeypatch, trial):
    args = SimpleNamespace(fast_model=None, fast_base_url=None)
    with fast_for(args) as provider:
        assert provider is None
    args.fast_model = "fast-test"
    for url in ("http://private.test", "https://user@private.test", "https://private.test?token=a"):
        args.fast_base_url = url
        with pytest.raises(ValueError), fast_for(args):
            pass
    monkeypatch.setenv("WECHAT_V3_FAST_KEY", SYNTHETIC_KEY)
    args.fast_base_url = "https://api.deepseek.com"
    sent = []
    def respond(self, request, **kwargs):
        sent.append((request.headers["authorization"], json.loads(request.content)))
        return httpx.Response(200, json={"choices": [{"message": {"content": "[静默]"}, "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 22, "completion_tokens": 5}})
    monkeypatch.setattr(httpx.Client, "send", respond)
    with fast_for(args) as provider:
        trial.app.fast_provider = provider
        trial.app.set_participation(ROOM, free=True)
        trial.app.receive(ROOM, Message("test", ALICE, "谁想去看球？", trial.now[0]))
        trial.app.work_one()
        (auth, body), = sent
        assert auth == "Bearer " + SYNTHETIC_KEY and not trial.model.calls
        assert body["reasoning_effort"] == "none" and body["max_tokens"] == 200 and "tools" not in body


@pytest.mark.parametrize("reply", ["来聊聊。", "[静默]"])
def test_quick_join_is_metered_but_direct_goes_to_main(trial, fast, reply, capsys):
    app = trial.app
    app.set_participation(ROOM, free=True)
    fast.replies = [reply]
    rid = app.receive(ROOM, Message("chat", ALICE, "周日有人看球吗", trial.now[0]))
    assert app.work_one() == rid and not trial.model.calls and not fast.calls[0]["tools"]
    if reply != "[静默]":
        assert deliver(trial).text == reply
    with app.store.read() as db:
        row = db.execute("SELECT inputs,outputs FROM model_usage WHERE run=?", (rid,)).fetchone()
        assert tuple(row) == (10, 4)
    v3_trace.main(["--db", str(app.store.path), "--run", rid])
    report = capsys.readouterr().out
    assert all(key in report for key in ("fast_ds", "fast-test", '"ms":', '"decision":'))
    trial.model.replies = ["正式回复"]
    run(trial)
    assert len(fast.calls) == 1 and deliver(trial).text == "正式回复"


@pytest.mark.parametrize("code", ["policy_denied", "read_timeout", "model_timeout"])
def test_only_safe_facts_and_persona_go_to_fast(trial, fast, code):
    app = trial.app
    app.set_persona(ROOM, name="小夏", style="简短")
    def fail(*_):
        raise Rejected(code)
    def timeout():
        raise TimeoutError(SYNTHETIC_KEY)
    app.runner = replace(app.runner, assemble=fail)
    fast.replies = [timeout if code == "model_timeout" else "这回没查到，等会儿再试。"]
    rid = run(trial, "不应回显的正文")
    text = deliver(trial).text
    if code == "policy_denied":
        assert text == "这条内容有转发限制。" and not fast.calls
        return
    data = fast.calls[0]["messages"][0]["content"]
    assert "小夏" in data and "不应回显" not in data
    if code == "read_timeout":
        assert text == "这回没查到，等会儿再试。"
    else:
        with app.store.read() as db:
            detail = db.execute("SELECT detail FROM trace WHERE run=? AND code='model_timeout'", (rid,)).fetchone()
        assert "fast_ds" in detail[0] and SYNTHETIC_KEY not in detail[0] and "没能完成" in text


@pytest.mark.parametrize(("text", "relation"), [("好了没", "status"), ("别接着忙这件事啦", "cancel")])
def test_active_task_control(trial, fast, text, relation):
    def while_running():
        assert trial.app.receive(ROOM, Message("child", ALICE, text, trial.now[0]))
        return "正式结果"
    trial.model.replies = [while_running]
    fast.replies = [{"relation": relation}, "还在处理呢。" if relation == "status" else "好，停下了。"]
    rid = run(trial)
    assert deliver(trial).text == ("还在处理呢。" if relation == "status" else "好，停下了。")
    assert len(fast.calls) == 2
    if relation == "status":
        assert deliver(trial).text == "正式结果"
    else:
        assert not trial.app.delivery.claim(ROOM, "desk")
    with trial.app.store.read() as db:
        assert db.execute("SELECT 1 FROM trace WHERE run=? AND json_extract(nullif(detail,''),'$.decision')=?",
                          (rid, relation)).fetchone()


@pytest.mark.parametrize("kind", ["video", "image"])
def test_late_reference_reaches_real_device_queue(trial, fast, tmp_path, movies, kind):
    app, at = trial.app, trial.now[0]
    app.set_media(ROOM, enabled=True)
    fast.replies = [{"target": "m1"}]
    trial.model.replies = ["看到了。"]
    with running_gateway(app, register=False) as client, Device(tmp_path / "desk", client, ROOM, "desk") as d:
        def pulse():
            d.heartbeat(read="ok", desktop="ready", rejected=0)
        pulse()
        d.stage(Message("origin", "bob", "[媒体]", at, kind=kind, author="小王"))
        assert d.upload() == 1
        if kind == "image":
            d.upload_media(lambda *_: {})
        d.stage(Message("caption", "bob", "昨天的比赛", at + 1))
        assert d.upload() == 1
        trial.now[0] += 420_000
        pulse()
        d.stage(Message("ask", ALICE, "上面那个，评价一下", trial.now[0], True))
        assert d.upload() == 1 and not d.media_pending()
        rid = app.work_one()
        assert rid and not trial.model.calls
        pulse()
        pulse()
        assert d.media_pending() == 1
        d.upload_media(lambda source, parts: {parts[0]: movies[0].read_bytes() if kind == "video" else picture()})
        assert app.work_one() == rid and len(fast.calls) == 1
    prompt = fast.calls[0]["messages"][0]["content"]
    assert "昨天的比赛" in prompt and "origin" not in prompt and "image_url" not in prompt
    assert len(trial.model.calls[0]["messages"][0]["content"]) == (5 if kind == "video" else 2)
    with app.store.read() as db:
        details = [json.loads(r[0]) for r in db.execute("SELECT detail FROM trace WHERE run=? AND code='decision'", (rid,))]
        assert any(d.get("route") == "bind_media" and d.get("kind") == kind for d in details)


@pytest.mark.parametrize("case", ["forged", "denied", "expired", "explicit", "withdrawn", "one_call"])
def test_reference_is_only_a_scoped_hint(trial, fast, case):
    app, at = trial.app, trial.now[0]
    app.set_media(ROOM, enabled=True)
    if case == "one_call":
        with app.store.write() as db:
            quota.configure(db, ROOM.key, app.budget, personal_facts=2, shared_facts=2, max_calls=1,
                            daily_calls=0, per_turn=app.budget.per_turn)
    if case == "denied":
        app.grant(ROOM, ALICE, set(), denied={"history.read"})
    app.receive(ROOM, Message("video", "bob", "[视频]", at, kind="video"))
    trial.now[0] += 1_800_001 if case == "expired" else 500
    if case == "withdrawn":
        app.exclude(ROOM, "video")
    trial.model.replies = ["请指定。"]
    fast.replies = [{"target": "not-a-candidate"}]
    run(trial, "评价一下", reply_to="video" if case == "explicit" else "")
    assert len(fast.calls) == int(case == "forged")
    if case == "one_call":
        assert len(trial.model.calls) == 1 and deliver(trial).text == "请指定。"
    assert bool(app.clips.tickets(ROOM, "request")) == (case == "explicit")


def test_downgrade_uses_the_same_unsubmitted_attempt(queued):
    app = queued.app
    app.fast_provider = model = Model()
    model.replies = ["这边暂时发不了视频。"]
    with running_gateway(app) as http:
        packet = http.post("outbox/claim", json={"ready": True}).json()["packet"]
        assert packet["text"] == "这边暂时发不了视频。" and len(model.calls) == 1
        assert "发月报" not in str(model.calls)
        assert http.post("outbox/begin", json={"attempt": packet["attempt"]}).json()["permit"]
    with app.store.read() as db:
        row = db.execute("SELECT state,attempts,text FROM outbox WHERE id=?", (packet["item"],)).fetchone()
        assert tuple(row) == ("submitting", 1, packet["text"])


@pytest.mark.parametrize("answer", ["原来是指那个新出的开源项目，挺有意思。", "[静默]"])
def test_participation_lookup_escalates_read_only_to_main_brain(trial, fast, answer):
    from wechat_agent.v3.web.reader import Page

    from .native_support import names, tools

    app = trial.app
    app.grant(ROOM, ALICE, {"chat.mention", "web.search", "links.read"})
    app.set_web(ROOM, enabled=True, search=True)
    app.set_participation(ROOM, free=True)
    trial.web.allow_search = True
    trial.web.pages = [[Page("ok", "https://example.org/mitnc", "MITNC", "MITNC 是 MIT + No Claude 许可证")]]
    fast.replies = ["[查一下]"]
    trial.model.replies = [tools(("s1", "web_search", {"query": "MITNC 许可证"})), answer]
    rid = app.receive(ROOM, Message("slang", ALICE, "最近大家都在说的 MITNC 是啥啊", trial.now[0]))
    assert app.work_one() == rid
    assert len(fast.calls) == 1 and len(trial.model.calls) == 2
    assert names(trial.model.calls[0]) <= {"web_search", "web_fetch"}
    if answer == "[静默]":
        assert app.delivery.claim(ROOM, "desk") is None
    else:
        assert deliver(trial).text == answer
    with app.store.read() as db:
        assert db.execute(
            "SELECT 1 FROM trace WHERE run=? AND stage='participation' AND code='lookup'", (rid,)
        ).fetchone()
        assert db.execute(
            "SELECT 1 FROM trace WHERE run=? AND json_extract(nullif(detail,''),'$.decision')='lookup'", (rid,)
        ).fetchone()


def test_deepseek_primary_provider_maps_effort_and_output_limit(monkeypatch):
    from wechat_agent.v3.hosted.providers import provider_for

    monkeypatch.setenv("WECHAT_V3_MODEL_KEY", SYNTHETIC_KEY)
    sent = []

    def respond(self, request, **kwargs):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {
            "role": "assistant", "content": "", "reasoning_content": None,
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "ping", "arguments": "{}"}}],
        }, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}})

    monkeypatch.setattr(httpx.Client, "send", respond)
    args = SimpleNamespace(codex_auth=None, base_url="https://api.deepseek.com", model="deepseek-flash",
                           chat_continuation=True)
    provider = provider_for(args)
    try:
        resp = provider.chat(instructions="hi", messages=[{"role": "user", "content": "yo"}],
                             tools=[{"type": "function", "function": {"name": "ping", "parameters": {}}}],
                             reasoning_effort="medium", max_output_tokens=256)
    finally:
        provider.close()
    assert sent[0]["reasoning_effort"] == "high" and sent[0]["max_tokens"] == 256
    assert resp.finish_reason == "tool_calls" and resp.chat_continuation is None


def test_free_participation_skips_followup_after_mentioning_other(trial, fast):
    app, now = trial.app, trial.now
    app.set_participation(ROOM, free=True)
    fast.replies = ["不该插话"]
    assert app.receive(ROOM, Message("m1", ALICE, "@别人 为什么好几天没更新了", now[0])) is None
    now[0] += 10_000
    assert app.receive(ROOM, Message("m2", ALICE, "你到底在干嘛", now[0])) is None
    now[0] += 65_000
    assert app.receive(ROOM, Message("m3", ALICE, "今天晚饭吃啥", now[0])) is not None


def test_empty_mention_binds_recent_non_question_and_persona_is_in_system_prompt(trial):
    app, now = trial.app, trial.now
    app.set_persona(ROOM, name="刻晴", style="你是刻晴，做事利落。")
    trial.model.replies = ["好的，这就看。"]
    assert app.receive(ROOM, Message("stmt", ALICE, "人设提示词看下", now[0])) is None
    now[0] += 7_000
    rid = app.receive(ROOM, Message("poke", ALICE, "", now[0], addressed=True))
    assert rid and app.work_one() == rid
    assert "你是刻晴，做事利落。" in trial.model.calls[0]["instructions"]
    assert "人设提示词看下" in trial.model.calls[0]["messages"][0]["content"]


def test_bare_mention_handles_quote_and_standalone_poke_and_merges_quick_followup(trial):
    app, now = trial.app, trial.now
    # 1. Quoted message + bare @ immediately triggers with quote context.
    assert app.receive(ROOM, Message("orig", "bob", "今晚去吃火锅吗", now[0])) is None
    now[0] += 1_000
    trial.model.replies = ["可以呀，去哪家？"]
    rid1 = app.receive(ROOM, Message("qbare", ALICE, "", now[0], addressed=True, reply_to="orig"))
    assert rid1 and app.work_one() == rid1
    req1 = json.loads(trial.model.calls[-1]["messages"][0]["content"])
    assert req1["request"] == "看看引用的内容。" and req1["quote"]["text"] == "今晚去吃火锅吗"
    # 2. Standalone bare @ without prior message still triggers (poke).
    now[0] += 40_000
    trial.model.replies = ["怎么了，叫我干嘛？"]
    rid2 = app.receive(ROOM, Message("poke2", ALICE, "", now[0], addressed=True))
    assert rid2 and app.work_one() == rid2
    assert json.loads(trial.model.calls[-1]["messages"][0]["content"])["request"] == "（空@叫了你一声）"
    # 3. Bare @ followed quickly by text coalesces into the same run when merge_ms > 0.
    app.merge_ms = 600
    now[0] += 40_000
    rid3 = app.receive(ROOM, Message("poke3", ALICE, "", now[0], addressed=True))
    now[0] += 500
    assert app.receive(ROOM, Message("follow3", ALICE, "帮我看看天气", now[0])) == rid3
    now[0] += 3_000
    trial.model.replies = ["今天晴。"]
    assert app.work_one() == rid3
    assert json.loads(trial.model.calls[-1]["messages"][0]["content"])["request"] == "帮我看看天气"
