"""Same-scope reuse, separate checks and part receipts. Fake web and model, real MP4."""

from dataclasses import replace

import pytest

from wechat_agent.v3.workspace import assets

from .native_support import attachment_choices, tools
from .support import ALICE, ROOM, deliver
from .test_media import picture
from .test_shares import OK, OTHER, URL, request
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
    rid = forward(visual, layout="direct")
    assert visual.app.status(ROOM, ALICE, rid)["delivery"] == ["pending"] * 3
    assert len(visual.transfers) == 2
    assert deliver(visual).kind == "text"
    first = confirm_image(visual)
    assert first.kind == "image" and assets.load_image(visual.app.store.root, first.asset)
    d = visual.app.delivery
    for i in range(2):
        last = d.claim(ROOM, "desk")
        assert last.kind == "image" and last.asset != first.asset
        assert d.receipt(ROOM, "desk", last.attempt, "before_submit") == "pending"
        visual.now[0] += (i + 1) * 1000
    final = d.claim(ROOM, "desk")
    assert final.number == 3 and final.item == last.item
    assert d.begin(ROOM, "desk", final.attempt)
    visual.now[0] += 65_000
    visual.app = visual.reopen()
    assert not visual.app.delivery.claim(ROOM, "desk")
    state = visual.app.status(ROOM, ALICE, rid)
    assert state["delivery"] == ["confirmed", "confirmed", "uncertain"] and state["outcome"] == "uncertain"
    assert (
        visual.app.delivery.receipt(ROOM, "desk", final.attempt, "confirmed", digests=[d for _, d in final.parts])
        == "confirmed"
    )
    assert visual.app.status(ROOM, ALICE, rid)["outcome"] == "confirmed"
    assert not visual.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize(("layout", "expected"), [
    ("auto", ["text", "image", "image"]),
    ("direct", ["text", "image", "image"]),
    ("bundle", ["forward_bundle"]),
])
def test_three_parts_prefer_direct_even_with_verified_bundle_device(visual, layout, expected):
    visual.app.verified_original_devices = {(ROOM.key, "desk", "forward_bundle")}
    rid = forward(visual, layout=layout)
    with visual.app.store.read() as db:
        actual = db.execute("SELECT kind FROM outbox WHERE s=? AND run=? ORDER BY part", (ROOM.key, rid))
        assert [i[0] for i in actual] == expected


@pytest.mark.parametrize("layout", ["auto", "bundle"])
def test_caption_and_one_video_use_direct_unless_requested(clips, layout):
    clips.app.verified_original_devices = {(ROOM.key, "desk", "forward_bundle")}
    clips.reader.response = replace(clips.reader.response, images=())
    forward(clips, layout=layout, focus="video", answer="这是片中的那段镜头。")
    if layout == "auto":
        assert deliver(clips).kind == "text"
        assert deliver(clips).kind == "video"
    else:
        packet = clips.app.delivery.claim(ROOM, "desk")
        assert packet.kind == "forward_bundle" and len(packet.parts) == 2
    assert not clips.app.delivery.claim(ROOM, "desk")
