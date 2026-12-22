"""Originals, ordered selection and device receipts use distinct identities."""

import json
from dataclasses import replace
from hashlib import sha256

import pytest

from wechat_agent.v3.workspace import assets

from .native_support import ARTICLE, LINK, result, run, tools
from .support import ALICE, ROOM, deliver
from .test_media import picture

PICTURES = tuple("https://cdn.example.org/" + n + ".png" for n in ("red", "blue", "green"))
FETCH = tools(("media", "web_fetch", {"target": "link1", "focus": "images"}))
SEARCH = tools(("find", "web_search", {"query": "聊天截图", "include_media": True}))
MEDIA = "帮我把这篇的配图发过来 " + LINK


@pytest.fixture
def gallery(trial):
    r = trial
    r.app.set_video(ROOM, enabled=True, max_images=3)
    r.app.grant(ROOM, ALICE, {"history.read", "links.read", "web.search", "links.media"})
    r.web.allow_media = True
    r.web.files = {url: picture(color, (1400, 900)) for url, color in zip(PICTURES, ("red", "blue", "green"))}
    r.web.downloads = []

    def download(url, file, **kw):
        r.web.downloads.append(url)
        data = r.web.files[url]
        if isinstance(data, Exception):
            raise data
        return file.write(data)

    r.web.download = download
    return r


def approved(r, indices=(1,), *, call="media", name="select", layout="auto"):
    def select():
        ids = result(r.model.calls[-1], call)["asset_ids"]
        return tools((name, "attach", {"asset_ids": [ids[i] for i in indices], "layout": layout}))

    return select


def confirm(r, *, order=None):
    packet = r.app.delivery.claim(ROOM, "desk")
    assert packet and packet.parts
    assert r.app.delivery.begin(ROOM, "desk", packet.attempt)
    digests = [sha256(assets.load_image(r.app.store.root, f)).hexdigest() for f, _ in packet.parts]
    assert digests == [h for _, h in packet.parts]
    state = r.app.delivery.receipt(
        ROOM, "desk", packet.attempt, "confirmed", digests=digests if order is None else order
    )
    return packet, state


def load(r, n=3):
    r.web.pages = [replace(ARTICLE, images=PICTURES[:n])]
    r.model.replies = [FETCH]


def test_unconfirmed_or_wrong_digest_is_uncertain_and_never_retried(gallery):
    load(gallery, 1)
    gallery.model.replies.extend([approved(gallery, (0,)), "第一张"])
    rid = run(gallery, MEDIA)
    deliver(gallery)
    packet, state = confirm(gallery, order=["bad"])
    assert state == "uncertain"
    assets.sweep(gallery.app.store, before_ms=9_000_000_000_000)
    assert assets.load_image(gallery.app.store.root, packet.asset) == gallery.web.files[PICTURES[0]]
    assert not gallery.app.delivery.claim(ROOM, "desk") and gallery.app.status(ROOM, ALICE, rid)["outcome"] == "uncertain"


@pytest.mark.parametrize(
    "count,mode", [(1, "valid"), (3, "valid"), (3, "unverified"), (3, "mismatch"), (3, "type_only")]
)
def test_local_http_original_receipts_require_verified_device_and_order(gallery, tmp_path, count, mode):
    from wechat_agent.v3.delivery.device import Confirmation, Device

    from .http_support import running_gateway

    r = gallery
    load(r, count)
    r.model.replies.extend([approved(r, tuple(range(count)), layout="bundle"), "附件"])
    rid = run(r, MEDIA)
    deliver(r)
    fmt = "original_image" if count == 1 else "forward_bundle"
    if mode != "unverified":
        r.app.verified_original_devices = {(ROOM.key, "desk", fmt)}
    seen = []

    def submit(payload):
        seen.append(payload)
        if mode == "unverified":
            return True
        if mode == "type_only":
            return Confirmation("just-saw-a-photo")
        hashes = tuple(sha256(raw).hexdigest() for raw in payload.originals)
        return Confirmation("source-1", hashes if mode == "valid" else hashes[::-1])

    with (running_gateway(r.app, register=False) as http, Device(tmp_path / "desk", http, ROOM, "desk") as adapter):
        adapter.heartbeat(read="ok", desktop="ready", rejected=0)
        state = adapter.poll(lambda: True, submit, formats=(fmt,))
        assert state == ("uncertain" if mode in ("mismatch", "type_only") else "confirmed")
        assert not adapter.poll(lambda: True, submit, formats=(fmt,))
        assert len(seen) == 1
    if mode == "unverified":
        assert r.app.status(ROOM, ALICE, rid)["outcome"] == "partial"
        assert "设备" in seen[0].text and not seen[0].originals
    else:
        assert seen[0].originals == tuple(r.web.files[key] for key in PICTURES[:count])


MOVIE = "https://cdn.example.org/demo.mp4"
def _search_clip(r, page, *, attempts=()):
    results = [replace(ARTICLE, url=f"https://example.org/watch/{i}") for i in range(5)]
    if attempts:
        r.web.search_with_attempts = lambda *a, **kw: (results, attempts)
    else:
        r.web.pages = [results]
    r.web.pages.append(replace(page, url=results[1].url))
    r.model.replies = [
        tools(("search", "web_search", {"query": "B 站 演示视频"})),
        tools(("media", "web_fetch", {"target": "hit2", "include_media": True, "focus": "video"})),
    ]


@pytest.mark.parametrize("blocked", ["permission", "disabled", "declined", "duration"])
@pytest.mark.parametrize("auto", [True, False])
def test_search_hit_video_rechecks_consent_and_limits_before_download(gallery, blocked, auto):
    if blocked == "permission":
        gallery.app.grant(ROOM, ALICE, {"history.read", "links.read", "web.search"}, denied={"links.media"})
    if blocked == "disabled":
        gallery.app.set_video(ROOM, enabled=False)
    _search_clip(gallery, replace(ARTICLE, video=MOVIE, duration=100_000 if blocked == "duration" else 5))
    if auto:
        gallery.model.replies[1] = tools(("media", "web_fetch", {"target": "hit2", "include_media": True}))
    gallery.model.replies.append("视频时长超过上限，先看这里：[参考来源]" if blocked=="duration" else "只有介绍。")
    run(gallery, "搜个 B 站视频，" + ("只看介绍，不要发送" if blocked == "declined" else "直接发给我"))
    packet = deliver(gallery)
    assert gallery.web.calls and not gallery.web.downloads and packet.kind == "text"
    if blocked == "duration":
        assert "时长" in packet.text and "https://example.org/watch/1" in packet.text
    assert not gallery.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize("layout", ["auto", "bundle"])
def test_uncertain_submission_preserves_order_without_blocking_later_packets(gallery, layout):
    load(gallery, 2)
    gallery.model.replies.extend([approved(gallery, (0, 1), layout=layout), "两张图"])
    rid = run(gallery, MEDIA)
    delivery = gallery.app.delivery
    first = delivery.claim(ROOM, "desk")
    assert first.kind == "text" and not delivery.claim(ROOM, "desk")
    assert delivery.begin(ROOM, "desk", first.attempt) and not delivery.claim(ROOM, "desk")
    assert delivery.receipt(ROOM, "desk", first.attempt, "uncertain") == "uncertain"
    if layout == "auto":
        packet = deliver(gallery, "uncertain")
        assert packet.kind == "image" and packet.attempt != first.attempt
        assert confirm(gallery)[1] == "confirmed"
        assert gallery.app.status(ROOM, ALICE, rid)["delivery"] == ["uncertain", "uncertain", "confirmed"]
    else:
        assert deliver(gallery, "uncertain").kind == "forward_bundle"
    gallery.model.replies = ["后续独立任务"]
    run(gallery, "还在吗", key="another")
    previous = json.loads(gallery.model.calls[-1]["messages"][0]["content"]).get("previous_originals", [])
    assert [row["ordinal"] for row in previous] == ([2] if layout == "auto" else [])
    assert deliver(gallery).text == "后续独立任务"
    assert not delivery.claim(ROOM, "desk")


@pytest.mark.parametrize("request_text", ["别啰嗦，发图", "不要重复，换张照片发给我", "别发文字，只发图片"])
def test_unrelated_negation_does_not_veto_media(gallery, request_text):
    load(gallery, 1)
    gallery.model.replies.extend([approved(gallery, (0,)), ""])
    run(gallery, request_text + " " + LINK)
    assert deliver(gallery).kind == "image"


@pytest.mark.parametrize("request_text", ["别把第二张原图发给我", "先别发图", "只要文字", "先等我确认再发", "私聊发给我"])
def test_explicit_delivery_veto_is_shared_by_images_and_charts(request_text):
    from wechat_agent.v3.workspace.derived import Audience
    scope = Audience.from_request(request_text)
    assert not scope.here and not scope.may_plot
