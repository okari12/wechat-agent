"""From a selected mobile post to a bounded media read, with no real network or device."""

import json
from dataclasses import replace

import httpx
import pytest

from wechat_agent.v3.web.reader import Unsafe

from .native_support import FETCH, result, run, tools
from .support import ALICE, ROOM, deliver
from .test_media import picture
from .test_public_reader import BODY, reader
from .test_share_media import confirm_image, forward
from .test_share_media import visual as visual  # noqa: PLC0414 - pytest fixture
from .test_shares import request
from .test_shares import web as web  # noqa: PLC0414 - pytest fixture
from .test_site_requests import BACKUP, CLIP, NOTE, SHARED, SITES, note, shared
from .test_social_sources import ID, VIDEO, api
from .test_video import movies as movies  # noqa: PLC0414

SHORT = "https://v.douyin.com/demo/"
IDENT = "7134567890123456789"
LANDING = "https://www.iesdouyin.com/share/video/" + IDENT + "/"
PLAY = "https://aweme.snssdk.com/aweme/v1/play/?video_id=public&ratio=720p"
FALLBACK = "https://vod.douyinvod.com/a/movie.mp4"
COVER = "https://p3.douyinpic.com/cover.jpg"


def router(**kw):
    item = {
        "aweme_id": IDENT,
        "author": {"nickname": "演示作者"},
        "desc": "春季上新，周五开幕。",
        "video": {
            "duration": 32000,
            "cover": {"url_list": [COVER]},
            "play_addr": {"url_list": [PLAY, PLAY, FALLBACK]},
        },
    }
    item.update(kw)
    obj = {
        "loaderData": {
            "video_(id)/page": {
                "videoInfoRes": {"item_list": [item, {"desc": "其他推荐"}]}
            }
        }
    }
    return (
        "<script nonce='fixture'>window._ROUTER_DATA = "
        + json.dumps(obj)
        + ";</script>"
    )


def test_douyin_mobile_short_link_reads_only_the_selected_video_and_preserves_origin(
    trial,
):
    calls = []

    def respond(req):
        calls.append(req.headers["host"])
        assert "iPhone" in req.headers["user-agent"]
        if len(calls) == 1:
            return httpx.Response(
                302, headers={"location": LANDING + "?utm_id=ignored"}
            )
        return httpx.Response(200, html=router())

    trial.app.web = reader(respond, sites=SITES)
    trial.model.replies = [FETCH, "春季上新活动周五开始。[参考来源]"]
    run(trial, "读一下 " + SHORT)
    assert calls == ["v.douyin.com", "www.iesdouyin.com"]
    item = result(trial.model.calls[1], "read")["items"][0]
    assert item["title"] == "演示作者" and item["text"] == "春季上新，周五开幕。"
    assert item["source"] == "www.iesdouyin.com"
    assert LANDING in deliver(trial).text


def test_douyin_media_and_gallery():
    def read(raw):
        return reader(lambda _: httpx.Response(200, html=raw), sites=SITES).read(
            LANDING, route=shared(LANDING)
        )

    page = read(router())
    assert page.status == "ok" and page.images == (COVER,)
    assert page.duration == 32 and page.video_candidates == (PLAY, FALLBACK)
    items = [{"url_list": [f"https://p3.douyinpic.com/{i}.jpg"]} for i in range(16)]
    note_page = read(router(images=items, video={}))
    assert len(note_page.images) == 12 and not note_page.video
    assert note_page.images[11].endswith("/11.jpg")
    assert read(router(aweme_id="999")).status == "unreadable"
    assert (
        read(router().replace(";</script>", ";doSomething();</script>")).status
        == "unreadable"
    )


@pytest.mark.parametrize(
    ("banner", "status"),
    [
        ("<title>请登录后查看</title>", "login_required"),
        ("请完成人机验证", "restricted"),
        ("<div class='cf-turnstile'></div>", "restricted"),
    ],
)
def test_douyin_gate_takes_priority_over_embedded_data(banner, status):
    page = reader(
        lambda _: httpx.Response(200, html=banner + router()), sites=SITES
    ).read(LANDING, route=shared(LANDING))
    assert page.status == status and not (page.images or page.video or page.text)


def test_douyin_unapproved_redirect_is_never_requested():
    with pytest.raises(Unsafe, match="egress_denied"):
        reader(
            lambda _: httpx.Response(
                302, headers={"location": "https://douyin.com.evil.example/"}
            ),
            sites=SITES,
        ).read(SHORT, route=shared(SHORT))


def test_b23_model_observation_and_reply_cite_correct_part(trial):
    calls = []

    def respond(req):
        if req.headers["host"] == "b23.tv":
            return httpx.Response(
                302, headers={"location": VIDEO + "?p=2&tracking=drop"}
            )
        return api(calls)(req)

    trial.app.web = reader(respond, sites=SITES)
    trial.model.replies = [FETCH, "第二部分讨论了读书方法。[参考来源]"]
    run(trial, "读一下 https://b23.tv/test")
    item = result(trial.model.calls[1], "read")["items"][0]
    assert item["citation"] == VIDEO + "?p=2" and "示例" in item["title"]
    assert item["citation"] in deliver(trial).text


def test_b23_cache_partitions_episodes(web):
    calls = []

    def respond(req):
        if req.headers["host"] == "b23.tv":
            return httpx.Response(302, headers={"location": VIDEO})
        return api(calls)(req)

    web.app.web = reader(respond, sites=SITES)
    for index, part in enumerate([2, 1, 2]):
        def summarize():
            item = result(web.model.calls[-1],"read")["items"][0]
            return item["title"] + item["text"] + "[参考来源]"
        request(web, key=f"q{index}", question=f"读一下 https://b23.tv/one?p={part}", replies=[FETCH,summarize])
        text = deliver(web).text
        assert ("?p=2" in text) == (part == 2)
        assert ("示例" if part == 2 else "导言") in text
    assert calls.count("/x/web-interface/view") == 2


def test_note_identifier_and_stream_count_are_strict():
    def read(**fields):
        return reader(
            lambda _: httpx.Response(200, html=note(**fields)), sites=SITES
        ).read(NOTE)

    assert not read(noteId=ID.replace("a", "b")).video
    backups = [f"https://alt.xhscdn.net/{i}.mp4" for i in range(10)]
    page = read(
        video={
            "media": {"stream": {"h264": [{"masterUrl": CLIP, "backupUrls": backups}]}}
        }
    )
    assert page.video_candidates == (CLIP, *backups[:3])


def test_twelve_note_images_can_be_reviewed_and_reused_with_one_download_each(visual):
    seen = []
    raw = note(
        type="normal",
        imageList=[{"url": f"https://img.xhscdn.com/{i}.png"} for i in range(14)],
    )

    def respond(req):
        if req.headers["host"] == "img.xhscdn.com":
            seen.append(req.url.path)
            return httpx.Response(
                200, content=picture("green"), headers={"content-type": "image/png"}
            )
        return httpx.Response(200, html=raw)

    visual.app.web = reader(respond, sites=SITES, allow_media=True)
    visual.app.set_video(ROOM, enabled=True, max_images=12)
    for index in (1, 2):
        rid = forward(visual, f"q{index}", layout="direct", focus="images", question="把原图发来 " + NOTE)
        assert len(visual.app.status(ROOM, ALICE, rid)["delivery"]) == 13
        assert deliver(visual).kind == "text"
        assert [confirm_image(visual).kind for _ in range(12)] == ["image"] * 12
    assert sorted(seen) == sorted(f"/{i}.png" for i in range(12))


def test_site_video_falls_back_once_only_after_unreadable_stream(visual, movies):
    seen = []

    def respond(req):
        seen.append(req.headers["host"])
        if req.headers["host"].endswith("xiaohongshu.com"):
            return httpx.Response(200, html=note())
        payload = (
            movies[1].read_bytes()
            if req.headers["host"] == "alt.xhscdn.net"
            else b"incomplete"
        )
        return httpx.Response(
            200, content=payload, headers={"content-type": "video/mp4"}
        )

    visual.app.web = reader(respond, sites=SITES, allow_media=True)
    forward(visual, question="把视频发来 " + SHARED, focus="video", answer="见[参考来源]")
    assert seen == ["www.xiaohongshu.com", "sns-video-qc.xhscdn.com", "alt.xhscdn.net"]
    assert NOTE in deliver(visual).text
    assert deliver(visual).kind == "video"


@pytest.mark.parametrize(
    ("mode", "code"),
    [
        ("private", "egress_denied"),
        ("limit", "media_too_large"),
        ("wall", "login_required"),
        ("invalid", "media_unreadable"),
    ],
)
def test_media_error_preserves_verified_text_and_citation(trial, mode, code):
    calls = []

    def respond(req):
        calls.append(req.headers["host"])
        if req.headers["host"].endswith("xiaohongshu.com"):
            url = CLIP if mode != "private" else CLIP + "&authorization=internal"
            video = {
                "media": {
                    "stream": {"h264": [{"masterUrl": url, "backupUrls": [BACKUP]}]}
                }
            }
            return httpx.Response(200, html=note(video=video))
        if mode == "wall":
            return httpx.Response(
                302, headers={"location": "/login?redirectPath=example"}
            )
        if mode == "limit":
            return httpx.Response(
                200,
                headers={
                    "content-type": "video/mp4",
                    "content-length": str(150 * 1024**2),
                },
            )
        return httpx.Response(200, html="Unavailable")

    trial.app.web = reader(respond, sites=SITES, allow_media=True)
    trial.app.set_video(ROOM, enabled=True)
    trial.app.grant(
        ROOM, ALICE, {"links.read", "links.media", "web.search", "history.read"}
    )
    trial.model.replies = [
        tools(("get", "web_fetch", {"target": "link1", "focus": "video"})),
        "首批配有支架。视频没有发送，原帖在这儿：[参考来源]",
    ]
    run(trial, "概括正文并且发视频 " + NOTE)
    reply = result(trial.model.calls[1], "get")
    assert reply["items"][0]["text"] == BODY and reply["gaps"][0]["safe_code"] == code
    assert len(calls) == (1 if mode == "private" else 3 if mode == "invalid" else 2)
    text = deliver(trial).text
    assert "支架" in text and text.count(NOTE) == 1 and "视频没有发送" in text
    assert not trial.app.delivery.claim(ROOM, "desk")


def test_backup_shares_total_download_budget_with_primary(visual, movies):
    source = "https://cdn.example/first.mp4"
    visual.reader.response = replace(
        visual.reader.response, video=source, video_candidates=(source, BACKUP)
    )
    visual.files.update({source: b"incomplete", BACKUP: movies[1].read_bytes()})
    forward(visual, focus="video")
    assert visual.transfers[0][1]["max_bytes"] - visual.transfers[1][1][
        "max_bytes"
    ] == len(b"incomplete")


@pytest.mark.parametrize("reverse", [False, True])
def test_twelve_reviewed_images_pass_device_and_gateway_only_in_order(
    trial, tmp_path, reverse
):
    from hashlib import sha256

    from wechat_agent.v3.delivery.device import Confirmation, Device

    from .http_support import running_gateway
    from .test_read_assets import approved

    raw = note(
        type="normal",
        imageList=[{"url": f"https://img.xhscdn.com/{i}.png"} for i in range(13)],
    )
    images = [picture((i, 32, 77)) for i in range(12)]

    def respond(req):
        if req.headers["host"] == "img.xhscdn.com":
            png = images[int(req.url.path[1:-4])]
            return httpx.Response(
                200, content=png, headers={"content-type": "image/png"}
            )
        return httpx.Response(200, html=raw)

    trial.app.web = reader(respond, sites=SITES, allow_media=True)
    trial.app.grant(
        ROOM, ALICE, {"history.read", "links.media", "links.read", "web.search"}
    )
    trial.app.set_video(ROOM, enabled=True, max_images=12)
    trial.model.replies = [
        tools(("media", "web_fetch", {"target": "link1", "focus": "images"})),
        approved(trial, tuple(range(12))),
        "",
    ]
    rid = run(trial, "把这十二张原图按原顺序合并转发 " + NOTE)
    trial.app.verified_original_devices = {(ROOM.key, "desk", "forward_bundle")}
    sent = []

    def submit(packet):
        sent.append(packet.originals)
        digests = tuple(sha256(data).hexdigest() for data in packet.originals)
        return Confirmation("fixture", digests[::-1] if reverse else digests)

    with (
        running_gateway(trial.app, register=False) as http,
        Device(tmp_path / "client", http, ROOM, "desk") as client,
    ):
        client.heartbeat(read="ok", desktop="ready", rejected=0)
        client.poll(lambda: True, submit, formats=("forward_bundle", "original_image"))
    assert sent == [tuple(images)]
    assert trial.app.status(ROOM, ALICE, rid)["delivery"] == [
        "uncertain" if reverse else "confirmed"
    ]


def test_thirteenth_original_and_oversize_batch_are_rejected(monkeypatch):
    from base64 import b64encode
    from hashlib import sha256

    from wechat_agent.v3.contracts import Rejected
    from wechat_agent.v3.delivery.device import _payload
    from wechat_agent.v3.media import library as media

    data = picture()
    part = {
        "kind": "image",
        "image": b64encode(data).decode(),
        "sha256": sha256(data).hexdigest(),
    }
    packet = {"item": "fixture", "kind": "forward_bundle", "originals": [part] * 13}
    with pytest.raises(Rejected, match="invalid_packet"):
        _payload(ROOM, packet)
    monkeypatch.setattr(media, "MAX_BATCH", len(data) * 2 - 1)
    with pytest.raises(Rejected, match="invalid_packet"):
        _payload(ROOM, {**packet, "originals": [part] * 2})
