"""Same-scope reuse, separate checks and part receipts. Fake web and model, real MP4."""

from dataclasses import replace

import pytest

from wechat_agent.v3.app import Message
from wechat_agent.v3.workspace import assets

from .native_support import attachment_choices, result, tools
from .support import ALICE, ROOM, deliver
from .test_media import picture
from .test_shares import OK, OTHER, URL, card, request, seed
from .test_shares import web as web  # noqa: PLC0414 - shared pytest fixture
from .test_video import movies as movies  # noqa: PLC0414 - shared pytest fixture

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


def pick(r, layout="auto", *, indexes=None):
    def attach():
        handles = attachment_choices(r.model.calls[-1])
        assert handles
        chosen = handles if indexes is None else [handles[i] for i in indexes]
        return tools(("pick", "attach", {"asset_ids": chosen, "layout": layout}))

    return attach


def forward(r, key="q", *, scope=ROOM, layout="auto", focus="", question=None, answer=None):
    args = {"target": "link1", "include_media": True, "purpose": "deliver"}
    if focus:
        args["focus"] = focus
    replies = [tools(("read", "web_fetch", args)), pick(r, layout), answer or OK["text"]]
    return request(
        r, key, question=question or "把网页里的图片或视频也发一下 " + URL, scope=scope, replies=replies
    )


def confirm_image(r):
    from hashlib import sha256

    pkt = r.app.delivery.claim(ROOM, "desk")
    assert pkt and pkt.kind == "image"
    assert r.app.delivery.begin(ROOM, "desk", pkt.attempt)
    proof = [sha256((r.app.store.root / pkt.asset).read_bytes()).hexdigest()]
    assert r.app.delivery.receipt(ROOM, "desk", pkt.attempt, "confirmed", digests=proof) == "confirmed"
    return pkt


def test_reply_parts_are_ordered_no_duplicate_after_unconfirmed_and_late_ack(visual):
    r = visual
    rid = forward(r, layout="direct")
    assert r.app.status(ROOM, ALICE, rid)["delivery"] == ["pending"] * 3
    assert len(r.transfers) == 2
    assert deliver(r).kind == "text"
    first = confirm_image(r)
    assert first.kind == "image" and assets.load_image(r.app.store.root, first.asset)
    d = r.app.delivery
    for i in range(2):
        last = d.claim(ROOM, "desk")
        assert last.kind == "image" and last.asset != first.asset
        assert d.receipt(ROOM, "desk", last.attempt, "before_submit") == "pending"
        r.now[0] += (i + 1) * 1000
    final = d.claim(ROOM, "desk")
    assert final.number == 3 and final.item == last.item
    assert d.begin(ROOM, "desk", final.attempt)
    r.now[0] += 65_000
    r.app = r.reopen()
    assert not r.app.delivery.claim(ROOM, "desk")
    state = r.app.status(ROOM, ALICE, rid)
    assert state["delivery"] == ["confirmed", "confirmed", "uncertain"] and state["outcome"] == "uncertain"
    assert (
        r.app.delivery.receipt(ROOM, "desk", final.attempt, "confirmed", digests=[d for _, d in final.parts])
        == "confirmed"
    )
    assert r.app.status(ROOM, ALICE, rid)["outcome"] == "confirmed"
    assert not r.app.delivery.claim(ROOM, "desk")


def test_auto_share_reuses_verified_clip_reissues_handles_with_same_group_only(clips):
    r = clips
    for scope in (ROOM, OTHER):
        r.app.set_web(scope, enabled=True, auto=True)
    r.reader.response = replace(r.reader.response, images=())
    issued = []
    for i, room in enumerate((ROOM, ROOM, OTHER)):
        r.model.replies.extend([pick(r), ""])
        rid = card(r, str(i), scope=room)
        assert rid and r.app.work_one(lane="share") == rid
        assert len(r.transfers) == (1 if i < 2 else 2)
        assert len(r.model.calls) == (i + 1) * 2
        row = seed(r)
        assert row["assets"][0]["coverage"] == "sampled_frames"
        issued.extend(row["asset_ids"])
        packet = deliver(r, scope=room)
        assert packet.kind == "video" and packet.asset.endswith(".mp4")
        assert "temporary-url" not in str(r.model.calls)
    assert len(set(issued)) == 3


def test_legal_discussion_uses_main_loop_preview_not_a_review_model(clips):
    r = clips
    title = "儿子大了，该知道约炮和嫖娼的区别了"
    r.reader.response = replace(
        r.reader.response, images=(), title=title, text="普法课堂，讨论两种行为的区别。"
    )
    r.app.set_web(ROOM, enabled=True, auto=True)
    r.app.verified_original_devices = {(ROOM.key, "desk", "forward_bundle")}
    r.model.replies = [pick(r), "这条讲的是法律上的区别，视频放在一起了。"]
    rid = card(r, "law", title=title)
    assert rid and r.app.work_one(lane="share") == rid
    assert len(r.model.calls) == 2 and len(r.transfers) == 1
    assert "sampled_frames" in str(r.model.calls[0]) and "image_url" in str(r.model.calls[0])
    caption = deliver(r)
    assert caption.kind == "text" and "法律" in caption.text
    packet = deliver(r)
    assert packet.kind == "video" and packet.asset.endswith(".mp4")
    assert not r.app.delivery.claim(ROOM, "desk")


def test_model_can_decline_media_after_preview_without_publishing_unselected_originals(visual):
    r = visual
    r.app.set_web(ROOM, enabled=True, auto=True)
    r.model.replies = ["看完了，这两张图与问题关系不大。"]
    rid = card(r, "auto")
    assert rid and r.app.work_one() == rid
    assert len(r.model.calls) == 1 and len(seed(r)["assets"]) == 2
    assert deliver(r).kind == "text" and not r.app.delivery.claim(ROOM, "desk")


def test_manual_video_inspection_never_authorizes_the_original(clips):
    fetch = tools(("read", "web_fetch", {"target": "link1", "focus": "video", "purpose": "inspect"}))
    request(clips, question="只分析视频 " + URL, replies=[fetch, "从抽帧来看，这是演示。"])
    evidence = result(clips.model.calls[-1], "read")
    assert evidence["coverage"] == "sampled_frames" and evidence["preview"]
    assert not attachment_choices(clips.model.calls[-1])
    assert deliver(clips).kind == "text" and not clips.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize("disabled", ["member", "group", "host"])
def test_unavailable_media_does_not_block_verified_text(visual, disabled):
    r = visual
    if disabled == "member":
        r.app.grant(ROOM, ALICE, {"links.read"}, denied={"links.media"})
    elif disabled == "group":
        r.app.set_video(ROOM, enabled=False)
    else:
        r.reader.allow_media = False
    fetch = tools(("read", "web_fetch", {"target": "link1", "include_media": True}))
    request(r, question="看看这篇 " + URL, replies=[fetch, OK["text"]])
    assert not r.transfers and not attachment_choices(r.model.calls[-1])
    assert deliver(r).text == OK["text"]
    assert result(r.model.calls[-1], "read")["gaps"][0]["safe_code"] != "ok"


def test_no_delivery_after_revocation(visual):
    rid = forward(visual, layout="direct")
    assert deliver(visual).kind == "text"
    visual.app.grant(ROOM, ALICE, set())
    assert not visual.app.delivery.claim(ROOM, "desk")
    assert "confirmed" in visual.app.status(ROOM, ALICE, rid)["delivery"]


def test_corrupt_cached_asset_not_reused(visual):
    r = visual
    forward(r, layout="direct")
    deliver(r)
    item = confirm_image(r)
    confirm_image(r)
    (r.app.store.root / item.asset).write_bytes(b"wrong content")
    forward(r, "next", layout="direct")
    assert len(r.transfers) == 4
    deliver(r)
    assert confirm_image(r).asset != item.asset


def test_slow_transfer_does_not_hold_the_chat_worker(visual):
    r = visual
    r.app.set_web(ROOM, enabled=True, auto=True)
    original = r.reader.download
    from threading import Event, Thread

    started, release = Event(), Event()

    def slow(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    r.reader.download = slow
    rid = card(r, "async")
    r.model.replies = ["你好。", OK["text"]]
    worker = Thread(target=lambda: r.app.work_one(lane="share"))
    worker.start()
    try:
        assert started.wait(4)
        chat = r.app.receive(ROOM, Message("chat", ALICE, "你好", r.now[0], True))
        assert r.app.work_one(lane="chat") == chat
        assert "你好" in deliver(r).text
    finally:
        release.set()
        worker.join(6)
    assert not worker.is_alive() and r.app.status(ROOM, "bob", rid)["delivery"] == ["pending"]


def test_partial_assets_are_not_cached_as_complete(visual):
    r = visual
    r.files[PICTURES[1]] = b"bad"
    for n in range(2):
        forward(r, str(n), layout="direct")
        assert result(r.model.calls[-2], "read")["gaps"]
        deliver(r)
        assert deliver(r).kind == "image"
    assert len(r.transfers) == 4


@pytest.mark.parametrize("field", ["duration", "video_bytes"])
def test_media_hints_stop_large_video_before_downloading(visual, field):
    r = visual
    r.reader.response = replace(r.reader.response, video=CLIP, **{field: 300 * 1024**2})
    fetch = tools(("read", "web_fetch", {"target": "link1", "focus": "video"}))
    request(r, question="看看 " + URL, replies=[fetch, "正文里的队列改进可以读到，视频超过上限了。"])
    data = result(r.model.calls[-1], "read")
    assert (
        not r.transfers
        and data["items"]
        and data["gaps"][0]["safe_code"] == ("video_duration" if field == "duration" else "media_too_large")
    )
    assert "队列" in deliver(r).text and not r.app.delivery.claim(ROOM, "desk")


def test_new_install_explicit_defaults_and_disabled_runtime_never_fetches_media(tmp_path):
    from wechat_agent.v3.app import Application
    from wechat_agent.v3.policy.access import bind_local

    from .support import Model
    from .test_shares import Reader

    model = Model()
    model.supports_vision = True
    reader = Reader()
    reader.allow_media = False
    reader.response = replace(reader.response, images=PICTURES)
    from wechat_agent.v3.hosted.providers import NativeRead

    app = Application(
        tmp_path, native_read=NativeRead("responses", "sample", True), provider=model, web=reader, merge_ms=0
    )
    try:
        bind_local(app.store, ROOM, ALICE, vision=True, web=True, share_media=True, auto=True)
        assert app.video_settings(ROOM)["enabled"]
        model.replies = [OK["text"]]
        app.receive(ROOM, Message("link", ALICE, URL, app.clock()))
        assert app.work_one()
        assert app.delivery.claim(ROOM, "desk").kind == "text"
        app.grant(ROOM, ALICE, set())
        bind_local(app.store, ROOM, ALICE, vision=True, web=True, share_media=True)
        with app.store.read() as db:
            assert not db.execute("SELECT 1 FROM grants WHERE capability='links.media'").fetchone()
    finally:
        app.close()


def test_auto_share_default_member_can_choose_assets_without_layout_or_personal_grants(clips):
    from .native_support import names

    r = clips
    r.app.set_web(ROOM, enabled=True, auto=True)
    r.app.verified_original_devices = {(ROOM.key, "desk", "forward_bundle")}

    def send():
        return tools(("pick", "attach", {"asset_ids": seed(r)["asset_ids"]}))

    r.model.replies = [send, "这段有意思。"]
    rid = card(r, "auto", actor="new-member")
    assert rid and r.app.work_one(lane="share") == rid
    first = r.model.calls[0]
    assert "attach" in names(first) and not names(first) & {"memory", "schedule", "create_image"}
    assert "attach 选取 asset_id" in str(first["messages"]) and "layout 默认 auto" in str(first["messages"])
    assert "视频抽帧=" in str(first["messages"]) and "图片=" in str(first["messages"])
    assert len(attachment_choices(first)) == 3
    packet = r.app.delivery.claim(ROOM, "desk")
    assert packet.kind == "forward_bundle" and len(packet.parts) == 4


def test_auto_share_cannot_skip_member_denials(visual):
    r = visual
    r.app.set_web(ROOM, enabled=True, auto=True)
    r.app.grant(ROOM, "bob", {"links.read"}, denied={"links.read"})
    assert card(r, "blocked") is None
    assert not r.app.work_one(lane="share") and not r.reader.calls
    r.app.grant(ROOM, "bob", {"links.media"}, denied={"links.media"})
    r.model.replies = ["原文提到了队列。"]
    rid = card(r, "readable")
    assert rid and r.app.work_one(lane="share") == rid
    assert r.reader.calls and not r.transfers and not attachment_choices(r.model.calls[0])
    assert "attach 选取 asset_id" not in str(r.model.calls[0])
    assert deliver(r).kind == "text" and not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize(("layout", "expected"), [
    ("auto", ["text", "image", "image"]),
    ("direct", ["text", "image", "image"]),
    ("bundle", ["forward_bundle"]),
])
def test_three_parts_prefer_direct_even_with_verified_bundle_device(visual, layout, expected):
    r = visual
    r.app.verified_original_devices = {(ROOM.key, "desk", "forward_bundle")}
    rid = forward(r, layout=layout)
    with r.app.store.read() as db:
        actual = db.execute("SELECT kind FROM outbox WHERE s=? AND run=? ORDER BY part", (ROOM.key, rid))
        assert [i[0] for i in actual] == expected


@pytest.mark.parametrize("layout", ["auto", "bundle"])
def test_caption_and_one_video_use_direct_unless_requested(clips, layout):
    r = clips
    r.app.verified_original_devices = {(ROOM.key, "desk", "forward_bundle")}
    r.reader.response = replace(r.reader.response, images=())
    forward(r, layout=layout, focus="video", answer="这是片中的那段镜头。")
    if layout == "auto":
        assert deliver(r).kind == "text"
        assert deliver(r).kind == "video"
    else:
        packet = r.app.delivery.claim(ROOM, "desk")
        assert packet.kind == "forward_bundle" and len(packet.parts) == 2
    assert not r.app.delivery.claim(ROOM, "desk")
