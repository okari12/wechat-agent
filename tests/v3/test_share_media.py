"""Same-scope reuse, separate checks and part receipts. Fake web and model, real MP4."""
from dataclasses import replace

import pytest

from wechat_agent.v3 import assets
from wechat_agent.v3.app import Message
from wechat_agent.v3.public_reader import Page

from .support import ALICE, ROOM, bind, deliver, visible
from .test_media import picture
from .test_shares import ALLOW, DENY, OK, OTHER, URL, card, request
from .test_shares import web as web  # noqa: PLC0414 - shared pytest fixture
from .test_video import movies as movies  # noqa: PLC0414 - shared pytest fixture

FORWARD = {"action": "forward_share"}
INSPECT = {"action": "inspect_share"}
CLIP = "https://cdn.example/film.mp4?signature=temporary-url"
PICTURES = ("https://cdn.example/one.png", "https://cdn.example/two.png")


@pytest.fixture
def visual(web):
    r = web
    r.model.supports_vision = True
    r.reader.allow_media = True
    r.transfers = []
    r.files = {PICTURES[0]: picture("red"), PICTURES[1]: picture("blue")}

    def download(url, file, **kw):
        r.transfers.append((url, kw))
        return file.write(r.files[url])

    r.reader.download = download
    r.reader.response = replace(r.reader.response, images=PICTURES)
    for scope in (ROOM, OTHER):
        r.app.grant(scope, ALICE, {"history.read", "links.read", "links.media"})
        r.app.set_video(scope, enabled=True)
    return r


@pytest.fixture
def clips(visual, movies):
    visual.reader.response = replace(visual.reader.response, video=CLIP)
    visual.files[CLIP] = movies[1].read_bytes()
    return visual


def forward(r, key="q", *, scope=ROOM, more=(ALLOW, ALLOW, OK), plan=FORWARD):
    return request(r, key, question="把网页里的图片或视频也发一下 "+URL, scope=scope, plan=plan, more=more)


def test_reply_parts_are_ordered_no_duplicate_after_unconfirmed_and_late_ack(visual):
    r = visual
    rid = forward(r)
    assert r.app.status(ROOM, ALICE, rid)["delivery"] == ["pending"]*3
    assert len(r.transfers) == 2
    assert deliver(r).kind == "text"
    first = deliver(r)
    assert first.kind == "image" and assets.load_image(r.app.store.root, first.asset)
    d = r.app.delivery
    for i in range(2):
        last = d.claim(ROOM, "desk")
        assert last.kind == "image" and last.asset != first.asset
        assert d.receipt(ROOM, "desk", last.attempt, "before_submit") == "pending"
        r.now[0] += (i+1)*1000
    final = d.claim(ROOM, "desk")
    assert final.number == 3 and final.item == last.item
    assert d.begin(ROOM, "desk", final.attempt)
    r.now[0] += 65_000
    r.app = r.reopen()
    assert not r.app.delivery.claim(ROOM, "desk")
    state = r.app.status(ROOM, ALICE, rid)
    assert state["delivery"] == ["confirmed", "confirmed", "uncertain"] and state["outcome"] == "uncertain"
    assert r.app.delivery.receipt(ROOM, "desk", final.attempt, "confirmed") == "confirmed"
    assert r.app.status(ROOM, ALICE, rid)["outcome"] == "confirmed"
    assert not r.app.delivery.claim(ROOM, "desk")


def test_auto_share_reuses_verified_clip_by_scope_only_and_rechecks_both_reviews(clips):
    r = clips
    r.app.set_web(ROOM, enabled=True, auto=True)
    for i in range(2):
        r.model.replies.extend([ALLOW, ALLOW, OK])
        rid = card(r, str(i))
        assert rid and r.app.work_one() == rid
        summary = deliver(r)
        assert "减少了等待" in summary.text and "temporary-url" not in summary.text
        clip = deliver(r)
        assert clip.kind == "video" and not r.app.delivery.claim(ROOM, "desk")
        if i == 0:
            name = clip.asset
        assert clip.asset == name
        state = r.app.status(ROOM, "bob", rid)
        assert [t["stage"] for t in state["trace"] if t["code"] == "model_started"] == ["review", "review", "summary"]
        assert len(r.reader.calls) == len(r.transfers) == 1
        assert "temporary-url" not in str(r.model.calls) and "temporary-url" not in str(state)
    assert "media_cache_hit" in [t["code"] for t in state["trace"]]
    assert r.transfers[0][1]["max_bytes"] == 100 * 1024**2
    assert "video_frame" in str(r.model.calls[1]["messages"][0]["content"][0])
    forward(r, "other", scope=OTHER)
    assert deliver(r, scope=OTHER).kind == "text"
    assert deliver(r, scope=OTHER).asset != name and len(r.transfers) == 2


@pytest.mark.parametrize("decision", [dict(DENY, source="image"), dict(DENY, source="video_frame"), {}])
def test_visual_failure_never_summarizes_publishes_or_caches_hidden_material(visual, decision):
    r = visual
    forward(r, more=(ALLOW, decision))
    row = deliver(r)
    assert row.kind == "text" and "减少了等待" not in row.text and len(r.model.calls) == 2
    assert not r.app.delivery.claim(ROOM, "desk")
    assert not list(r.app.store.root.glob("v3-share-*"))
    with r.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM share_cache").fetchone()


def test_cached_material_is_reviewed_and_text_denial_prevents_network(visual):
    r = visual
    forward(r, more=(DENY,))
    assert not r.transfers and "群规则" in deliver(r).text
    forward(r, "allowed")
    for _ in range(3):
        deliver(r)
    forward(r, "review_again", more=(ALLOW, dict(DENY, source="image")))
    assert "群规则" in deliver(r).text and len(r.transfers) == 2
    assert not r.app.delivery.claim(ROOM, "desk")
    r.app.exclude(ROOM, "allowed")
    forward(r, "refetch")
    assert len(r.transfers) == 4


def test_manual_video_analysis_uses_its_own_limits_and_never_forwards(clips):
    r = clips
    r.app.set_video(ROOM, analysis_mb=11, analysis_s=15, duration_s=1)
    rid = forward(r, plan=INSPECT)
    assert r.transfers[0][1]["max_bytes"] == 11 * 1024**2
    assert "抽帧" in deliver(r).text and not r.app.delivery.claim(ROOM, "desk")
    assert r.app.status(ROOM, ALICE, rid)["outcome"] == "confirmed"
    assert not list(r.app.store.root.glob("*.mp4"))
    rid = forward(r, "too_long", more=(ALLOW, OK))
    text = deliver(r).text
    assert "时长" in text and "减少了等待" in text and not r.app.delivery.claim(ROOM, "desk")
    assert "video_duration" in str(r.app.status(ROOM, ALICE, rid)["trace"])


def test_no_media_for_ungranted_actor_or_disabled_group_or_forged_url(visual):
    r = visual
    for i, cmd in enumerate([dict(FORWARD, url=CLIP), FORWARD, INSPECT]):
        if i == 1:
            r.app.set_skill(ROOM, "share_media", enabled=False)
        elif i == 2:
            r.app.set_skill(ROOM, "share_media", enabled=True)
            r.app.grant(ROOM, ALICE, {"links.read"})
        forward(r, str(i), plan=cmd, more=())
        assert deliver(r).kind == "text" and not r.transfers and not r.reader.calls
    assert "forward_share" not in visible(r.app)


def test_media_invalidated_before_or_after_summary_delivery(visual):
    r = visual
    rid = forward(r)
    deliver(r)
    r.app.set_video(ROOM, max_images=1)
    assert not r.app.delivery.claim(ROOM, "desk")
    assert r.app.status(ROOM, ALICE, rid)["outcome"] == "partial"
    bind(r.app, ROOM, ALICE, "second", FORWARD)
    r.model.replies = [ALLOW, ALLOW, lambda: r.app.grant(ROOM, ALICE, set()) or OK]
    r.app.receive(ROOM, Message("second", ALICE, "请发附图 "+URL, r.now[0], True))
    r.app.work_one()
    assert not r.app.delivery.claim(ROOM, "desk")


def test_broken_asset_is_not_reused_or_sent(visual):
    r = visual
    forward(r)
    deliver(r)
    first = deliver(r)
    deliver(r)
    (r.app.store.root / first.asset).write_bytes(b"bad")
    forward(r, "repair")
    assert len(r.transfers) == 4
    deliver(r)
    assert deliver(r).asset != first.asset


def test_slow_download_does_not_hold_the_chat_worker_and_manual_work_consumes_one_attempt(visual):
    from threading import Event

    from wechat_agent.v3.service import workers
    r, started, release, ordinary = visual, Event(), Event(), Event()
    original = r.reader.download

    def download(*a, **k):
        started.set()
        assert release.wait(4)
        return original(*a, **k)

    def speak():
        ordinary.set()
        return "你好"

    r.reader.download = download
    bind(r.app, ROOM, ALICE, "slow", FORWARD)
    r.model.replies = [ALLOW, speak, ALLOW, OK]
    rid = r.app.receive(ROOM, Message("slow", ALICE, "请发这条分享的图片 "+URL, r.now[0], True))
    with workers(r.app, ROOM, interval=.02):
        try:
            assert started.wait(2)
            other = r.app.receive(ROOM, Message("normal", "bob", "你好", r.now[0], True))
            assert ordinary.wait(1.5)
        finally:
            release.set()
    assert r.app.status(ROOM, "bob", other)["state"] == "committed"
    assert r.app.status(ROOM, ALICE, rid)["attempts"] == 1
    assert r.app.status(ROOM, ALICE, rid)["delivery"] == ["pending"]*3
    assert r.app.status(ROOM, ALICE, rid)["model_calls"] == 3


def test_direct_video_cache_keeps_only_the_frame_coverage(clips):
    r = clips
    r.reader.response = Page("partial", URL, channel="video", video=CLIP)
    for i in range(2):
        forward(r, str(i), more=(ALLOW, OK))
        assert "抽帧" in deliver(r).text
        assert deliver(r).kind == "video"
    assert len(r.transfers) == 1
    assert "partial" in str(r.model.calls[-1]["messages"])


def test_malformed_summary_is_not_published_with_visuals(visual):
    r = visual
    forward(r, more=(ALLOW, ALLOW, {"text": "内容错误", "refs": [99]}))
    assert "核实" in deliver(r).text
    assert not r.app.delivery.claim(ROOM, "desk")
    with r.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM share_payloads").fetchone()


def test_partially_visible_pages_cannot_become_full_coverage_on_reuse(visual):
    r = visual
    r.reader.response = replace(r.reader.response, status="partial")
    for key in ["first", "reuse"]:
        forward(r, key)
        assert "片段" in deliver(r).text
        deliver(r)
        deliver(r)
    assert len(r.transfers) == 2


@pytest.mark.parametrize("field,expected", [("duration","video_duration"), ("video_bytes","media_limit")])
def test_use_hints_to_stop_large_video_before_downloading(visual, field, expected):
    r = visual
    r.reader.response = replace(r.reader.response, video=CLIP, **{field: 300 * 1024**2})
    rid = forward(r, more=(ALLOW, OK))
    assert not r.transfers and expected in str(r.app.status(ROOM, ALICE, rid)["trace"])
    assert "上限" in deliver(r).text and not r.app.delivery.claim(ROOM, "desk")


def test_new_install_explicit_defaults_and_disabled_runtime_never_fetches_media(tmp_path):
    from wechat_agent.v3.access import bind_local
    from wechat_agent.v3.app import Application

    from .support import Model
    from .test_shares import Reader
    model = Model()
    model.supports_vision = True
    reader = Reader()
    reader.allow_media = False
    reader.response = replace(reader.response, images=PICTURES)
    app = Application(tmp_path, provider=model, web=reader, merge_ms=0)
    try:
        bind_local(app.store, ROOM, ALICE, vision=True, web=True, share_media=True, auto=True)
        assert app.video_settings(ROOM)["enabled"]
        model.replies = [ALLOW, OK]
        app.receive(ROOM, Message("link", ALICE, URL, app.clock()))
        assert app.work_one()
        assert app.delivery.claim(ROOM, "desk").kind == "text"
        app.grant(ROOM, ALICE, set())
        bind_local(app.store, ROOM, ALICE, vision=True, web=True, share_media=True)
        with app.store.read() as db:
            assert not db.execute("SELECT 1 FROM grants WHERE capability='links.media'").fetchone()
    finally:
        app.close()


def test_picture_only_page_needs_visual_review_and_keeps_its_label_on_reuse(visual):
    r = visual
    r.reader.response = Page("partial", URL, images=PICTURES)
    for key in ("first", "second"):
        forward(r, key, more=(ALLOW, {"text": "一张红色一张蓝色。", "refs": [1]}))
        reply = deliver(r).text
        assert "配图" in reply and "红色" in reply and "正文" in reply
        assert [deliver(r).kind for _ in range(2)] == ["image", "image"]
    assert len(r.transfers) == 2 and len(r.reader.calls) == 1 and len(r.model.calls) == 4


def test_denied_picture_only_page_does_not_publish_or_cache(visual):
    r = visual
    r.reader.response = Page("partial", URL, images=PICTURES)
    for key in ("first", "second"):
        forward(r, key, more=(dict(DENY, source="image"),))
        assert "群规则" in deliver(r).text
        assert not r.app.delivery.claim(ROOM, "desk")
    assert len(r.transfers) == 4 and len(r.reader.calls) == 2


def test_unavailable_pictures_do_not_allow_title_to_be_summarized(visual):
    r = visual
    r.reader.response = Page("partial", URL, title="首页", images=PICTURES)
    r.files[PICTURES[0]] = b"not a picture"
    forward(r, more=(ALLOW, OK))
    text = deliver(r).text
    assert "附件" in text and "等待时间" not in text and len(r.model.calls) == 1


def test_simple_read_does_not_fetch_picture_only_material(visual):
    visual.reader.response = Page("partial", URL, images=PICTURES)
    request(visual, question="读 " + URL, more=())
    assert "正文" in deliver(visual).text and not visual.transfers
