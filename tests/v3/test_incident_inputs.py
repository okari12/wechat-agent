"""De-identified failures, replayed against real intake, durable claims and delivery."""

import json

import pytest

from adapters.windows_wechat.v3.messages import _address
from evals.v3.golden.measure import _retried
from evals.v3.golden.observation import Attempt, Observation
from wechat_agent.core.links import extract_urls
from wechat_agent.v3.context.excerpts import clean
from wechat_agent.v3.contracts import Message
from wechat_agent.v3.intake.burst import QUIET_MS
from wechat_agent.v3.persistence import runtime
from wechat_agent.v3.web.reader import PublicReader

from .support import ALICE, ROOM, bind, deliver
from .test_media import images, offer, picture, put


def send(rig, key, text, *, actor=ALICE, direct=True, reply=""):
    return rig.app.receive(ROOM, Message(key, actor, text, rig.now[0], direct, reply_to=reply))


@pytest.mark.parametrize("punct", list("，。；！？"))
def test_request_keeps_constraints_after_url_without_tracking_data(punct):
    url = "https://example.org/中文?q=private"
    message = "读一下" + url + punct + "别外搜，也别设提醒"
    assert extract_urls(message) == [url]
    assert clean(message) == "读一下[已隐藏]" + punct + "别外搜，也别设提醒"


def test_tail_mention_requires_a_single_addressee():
    assert _address("查下我的定时任务\u2005@助手", {"助手"}) == (True, "查下我的定时任务")
    for text in ("@甲 帮我下 @助手", "邮件 alice@助手", "示例 “@助手”", "@助手 问 @乙"):
        assert not _address(text, {"助手"})[0]


def test_access_wall_then_empty_requires_a_second_semantic_change():
    events = Observation(
        attempts=[
            Attempt("read", "https://example.org", "restricted", True),
            Attempt("search", "展览 时间", "empty", True),
        ]
    )
    faults = []

    def measure():
        _retried(events, lambda *args: faults.append(args), lambda *args: None)

    measure()
    assert ("G4", "no_changed_retry") in faults
    faults.clear()
    events.attempts.append(Attempt("search", "展览 日期", "ok"))
    measure()
    assert not faults


def test_wechat_captcha_redirect_without_magic_words_is_never_an_article(monkeypatch):
    reader = PublicReader()
    shell = "轻触查看原文 微信扫一扫关注该公众号 继续访问 取消 确定 我知道了 稍后再试"
    redirected = "https://mp.weixin.qq.com/mp/wappoc_appmsgcaptcha?target_url=secret"
    monkeypatch.setattr(reader.http, "get", lambda *a, **k: (redirected, 200, "text/html", shell))
    page = reader.read("https://mp.weixin.qq.com/s/abc")
    assert page.status == "restricted" and not page.text and "secret" not in page.url
    genuine = (
        '<title>安全验证的设计与实现</title><div id="js_content">'
        + "这里是有具体论证的示例文章。" * 12
        + "</div>"
    )
    monkeypatch.setattr(reader.http, "get", lambda url, **k: (url, 200, "text/html", genuine))
    page = reader.read("https://mp.weixin.qq.com/s/xyz")
    assert page.status == "ok" and "具体论证" in page.text


def test_bare_mention_binds_one_previous_unanswered_question_only_once_after_restart(rig):
    assert not send(rig, "question", "今天在哪个厅？", direct=False)
    rig.now[0] += 2800
    run = send(rig, "ping", "")
    assert run
    rig.app = rig.reopen()
    rig.now[0] += 3500
    rig.model.replies = ["东厅。"]
    assert rig.app.work_one() == run
    assert "今天在哪个厅" in json.loads(rig.model.calls[0]["messages"][0]["content"])["request"]
    assert deliver(rig).text == "东厅。"
    rig.now[0] += 90_001
    assert not send(rig, "new", "晚安", direct=False)
    assert not send(rig, "ping2", "")


def setup_images(rig):
    rig.model.supports_vision = True
    rig.app.grant(ROOM, ALICE, {"history.read", "media.read"})
    rig.app.set_media(ROOM, enabled=True)


def test_bare_mention_binds_own_picture_168_seconds_ago_despite_another_sender(rig):
    setup_images(rig)
    put(rig, offer(rig, "mine", ago=0), picture())
    rig.now[0] += 168_000
    put(rig, offer(rig, "other", actor="bob"), picture("blue"))
    run = send(rig, "ping", "")
    assert run
    rig.now[0] += 3500
    bind(rig.app, ROOM, ALICE, "ping", {"action": "inspect"})
    rig.model.replies = [{"text": "红色的图。"}]
    assert rig.app.work_one() == run
    assert images(rig.model.calls[-1]) == [(255, 0, 0)]
    assert deliver(rig).text == "红色的图。"
    rig.now[0] += 90_001
    assert not send(rig, "next", "好了", direct=False)
    assert not send(rig, "again", "")


@pytest.mark.parametrize(
    "boundary",
    [
        "someone_else",
        "multiple",
        "excluded",
        "expired",
        "changed_grant",
        "new_topic",
        "backfill",
        "new_request",
    ],
)
def test_bare_mention_does_not_guess_or_resurrect_a_reference(rig, boundary):
    setup_images(rig)
    if boundary == "backfill":
        rig.app.backfill(ROOM, [Message("a", ALICE, "这图呢？", rig.now[0])])
    else:
        offer(rig, "a", actor="bob" if boundary == "someone_else" else ALICE)
    if boundary == "multiple":
        offer(rig, "b")
    if boundary == "excluded":
        rig.app.exclude(ROOM, "a")
    if boundary == "changed_grant":
        rig.app.grant(ROOM, ALICE, {"media.read"})
    if boundary == "expired":
        rig.now[0] += 180_001
    if boundary == "new_topic":
        send(rig, "topic", "不说这个了，先吃饭", direct=False)
    if boundary == "new_request":
        send(rig, "asked", "这图画的什么？")
    assert not send(rig, "ping", "")


@pytest.mark.parametrize("reason", ["waiting_media", "waiting_share", "waiting_report"])
@pytest.mark.parametrize("control", ["别发了", "麻烦先停一下"])
def test_cancel_during_wait_cannot_be_claimed_by_a_second_worker(rig, reason, control):
    parent = send(rig, "a", "帮忙看一下")
    with rig.app.store.write() as db:
        row = runtime.claim_run(db, rig.now[0])
        runtime.finish_run(db, row, "queued", reason, rig.now[0])
        db.execute("UPDATE runs SET ready=ready+20000 WHERE id=?", (parent,))
    child = send(rig, "cancel", control)
    rig.app = rig.reopen()
    assert rig.app.status(ROOM, ALICE, child)["parent"] == parent
    with rig.app.store.write() as db:
        current = runtime.claim_run(db, rig.now[0])
        assert current["id"] == parent
        assert not runtime.claim_run(db, rig.now[0])
        runtime.finish_run(db, current, "queued", reason, rig.now[0])
    rig.model.replies = [{"relation": "cancel"}]
    assert rig.app.work_one() == parent
    assert rig.app.status(ROOM, ALICE, parent)["state"] == "cancelled"
    assert "已停止" in deliver(rig).text
    assert not rig.app.work_one()
    assert not rig.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize("tail", ["?token=TEST_ONLY", "#secret=TEST_ONLY", "/more(TEST_ONLY)?key=x"])
def test_privacy_redaction_covers_parenthesized_url_but_not_request_constraints(tail):
    value = clean("请看 https://example.org/a(b)" + tail + "，别外搜")
    assert "TEST_ONLY" not in value and value.endswith("，别外搜")


def test_text_binding_never_authorizes_inspecting_someone_elses_image(rig):
    setup_images(rig)
    put(rig, offer(rig, "bob", actor="bob"), picture())
    send(rig, "q", "今天在哪个厅？", direct=False)
    run = send(rig, "ping", "")
    rig.model.replies = [{"action": "inspect", "which": "group"}, {"text": "不该出现"}]
    rig.now[0] += 3500
    assert rig.app.work_one() == run
    assert len(rig.model.calls) == 1 and "data:image" not in str(rig.model.calls)


def test_followup_keeps_both_the_question_and_the_later_constraint(rig):
    rig.app.merge_ms = QUIET_MS
    send(rig, "q", "今天在哪个厅？", direct=False)
    run = send(rig, "ping", "")
    assert send(rig, "extra", "只说地点", direct=False) == run
    with rig.app.store.read() as db:
        row = db.execute("SELECT * FROM runs WHERE id=?", (run,)).fetchone()
        body = runtime.inputs(db, row)[0]["body"]
        assert "今天在哪个厅" in body and "只说地点" in body


@pytest.mark.parametrize("kind", ["text/html", "text/plain"])
def test_wechat_empty_verification_body_cannot_pass_with_a_fake_article_container(monkeypatch, kind):
    reader = PublicReader()
    text = "请完成安全验证后继续访问。" * 3
    raw = text if kind == "text/plain" else f'<div id="js_content">{text}</div>'
    monkeypatch.setattr(reader.http, "get", lambda url, **kw: (url, 200, kind, raw))
    assert reader.read("https://mp.weixin.qq.com/s/abc").status == "restricted"


def test_multiple_waiters_require_an_explicit_target_and_release_the_other_after_a_quote(rig):
    parents = []
    for i in range(2):
        # Distinct original requests have already been admitted, each with its own wait.
        rid = send(rig, f"parent{i}", "看下这个材料", reply=f"separate{i}")
        with rig.app.store.write() as db:
            row = runtime.claim_run(db, rig.now[0])
            assert row["id"] == rid
            runtime.finish_run(db, row, "queued", "waiting_media", rig.now[0])
            db.execute("UPDATE runs SET ready=ready+20000 WHERE id=?", (rid,))
        parents.append(rid)
    child = send(rig, "cancel", "别发了")
    assert rig.app.status(ROOM, ALICE, child)["reason"] == "ambiguous_target"
    assert "请引用" in deliver(rig).text and not rig.model.calls
    rig.app = rig.reopen()
    rig.now[0] += 21_000
    assert not rig.app.work_one()
    correction = send(rig, "explicit", "停掉这件", reply="parent0")
    assert rig.app.status(ROOM, ALICE, correction)["parent"] == parents[0]
    bind(rig.app, ROOM, ALICE, "parent1", {"action": "help"})
    rig.model.replies = [{"relation": "cancel"}]
    assert rig.app.work_one() == parents[0]
    assert "已停止" in deliver(rig).text
    assert rig.app.work_one() == parents[1] and "记住" in deliver(rig).text


@pytest.mark.parametrize(
    "value", ["sk-" + "a" * 25, "wxid_anon", "0" * 8 + "@chatroom", "192.0.2.44", "Bearer demo-token-only"]
)
def test_adjacent_chinese_prose_does_not_hide_the_boundary_of_sensitive_fields(value):
    from wechat_agent.v3.context.excerpts import clean, excerpt

    text = "不要公开" + value + "也不要联网"
    assert clean(text, None) == "不要公开[已隐藏]也不要联网"
    assert value not in excerpt(text, 14)
