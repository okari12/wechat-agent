"""Originals, ordered selection and device receipts use distinct identities."""

import json
from dataclasses import replace
from hashlib import sha256
from threading import Barrier

import pytest

from wechat_agent.providers.codex_responses import _convert_tools_to_responses_tools
from wechat_agent.v3.workspace import assets

from .native_support import (
    ARTICLE,
    LINK,
    attachment_choices,
    attachment_limit,
    names,
    result,
    run,
    tools,
)
from .support import ALICE, ROOM, deliver
from .test_media import picture
from .test_video import movies as movies  # noqa: PLC0414 - shared pytest fixture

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


@pytest.mark.parametrize("network", [True, False])
def test_stalled_lookup_keeps_ready_selection_without_reopening_the_loop(gallery, network):
    r = gallery
    if not network:
        r.app.grant(ROOM, ALICE, {"history.read", "links.read", "links.media"}, denied={"web.search"})
    load(r, n=1)
    r.model.replies.extend([
        tools(("local1", "recall", {"query": "行星 北京"})),
        tools(("local2", "recall", {"query": "观测"})),
        approved(r, (0,)), "",
    ])
    run(r, MEDIA)
    assert names(r.model.calls[-2]) == ({"attach", "web_search"} if network else {"attach"})
    assert not names(r.model.calls[-1])
    packet, state = confirm(r)
    assert packet.kind == "image" and state == "confirmed"
    assert [kind for kind, *_ in r.web.calls] == ["read"]


@pytest.mark.parametrize("caption", ["", "[参考来源]"])
def test_media_only_bundle_has_no_standalone_citation(gallery, caption):
    r = gallery
    load(r)
    r.model.replies.extend([approved(r, (0, 1, 2), layout="bundle"), caption])
    run(r, "把这三张原图按原顺序合并转发 " + LINK)
    packet, state = confirm(r)
    assert packet.kind == "forward_bundle" and len(packet.parts) == 3 and state == "confirmed"
    assert not r.app.delivery.claim(ROOM, "desk")


def test_same_scope_second_original_exact_bytes_and_no_preview_substitution(gallery):
    r = gallery
    load(r)
    r.model.replies.extend([approved(r), "第二张在这里"])
    rid = run(r, "把网页里的第二张原图发一下 " + LINK)
    assert attachment_limit(r.model.calls[0]) > 0 and not attachment_choices(r.model.calls[0])
    assert "attach" in names(r.model.calls[-2])
    assert "第二" in deliver(r).text
    packet, state = confirm(r)
    assert state == "confirmed" and packet.kind == "image" and len(packet.parts) == 1
    assert assets.load_image(r.app.store.root, packet.asset) == r.web.files[PICTURES[1]]
    assert r.app.status(ROOM, ALICE, rid)["delivery"] == ["confirmed", "confirmed"]


def test_parallel_order_sparse_missing_positions_and_no_hidden_image_send(gallery):
    r = gallery
    entry = Barrier(3, timeout=2)
    original = r.web.download

    def parallel(*args, **kw):
        entry.wait()
        return original(*args, **kw)

    r.web.download = parallel
    r.web.files[PICTURES[1]] = OSError("private url")
    load(r)
    r.model.replies = [FETCH, approved(r, (1, 0, 1)), "两张图"]
    run(r, MEDIA)
    data = result(r.model.calls[-2], "media")
    assert [a["ordinal"] for a in data["assets"]] == [1, 3] and data["gaps"][0]["ordinal"] == 2
    assert "private url" not in str(r.model.calls)
    deliver(r)
    packets = [confirm(r) for _ in range(2)]
    assert all(p.kind == "image" and state == "confirmed" for p, state in packets)
    assert [assets.load_image(r.app.store.root, p.asset) for p, _ in packets] == [
        r.web.files[PICTURES[i]] for i in (2, 0)
    ]


def test_unconfirmed_or_wrong_digest_is_uncertain_and_never_retried(gallery):
    r = gallery
    load(r, 1)
    r.model.replies.extend([approved(r, (0,)), "第一张"])
    rid = run(r, MEDIA)
    deliver(r)
    packet, state = confirm(r, order=["bad"])
    assert state == "uncertain"
    assets.sweep(r.app.store, before_ms=9_000_000_000_000)
    assert assets.load_image(r.app.store.root, packet.asset) == r.web.files[PICTURES[0]]
    assert not r.app.delivery.claim(ROOM, "desk") and r.app.status(ROOM, ALICE, rid)["outcome"] == "uncertain"


def test_follow_up_uses_presentation_order_new_handles_and_no_read_or_review(gallery):
    r = gallery
    load(r)
    r.model.replies.extend([approved(r, (0, 2, 1)), ""])
    run(r, "只发图，" + MEDIA)
    prior_ids = result(r.model.calls[-2], "media")["asset_ids"]
    for _ in range(3):
        packet, state = confirm(r)
        assert packet.kind == "image" and state == "confirmed"
    r.now[0] += 90_000

    def original():
        prior = json.loads(r.model.calls[-1]["messages"][0]["content"])["previous_originals"]
        handle = next(row["target"] for row in prior if row["ordinal"] == 2)
        assert handle not in prior_ids
        return tools(("see", "web_fetch", {"target": handle}))

    r.model.replies = [original, approved(r, (0,), call="see"), "你要的第二张"]
    rid = run(r, "把第二张原图发给我", key="new")
    deliver(r)
    packet, state = confirm(r)
    assert (
        state == "confirmed" and assets.load_image(r.app.store.root, packet.asset) == r.web.files[PICTURES[2]]
    )
    assert len(r.web.calls) == 1 and len(r.web.downloads) == 3
    timeline = r.app.status(ROOM, ALICE, rid)["trace"]
    assert not any(e["stage"] == "review" for e in timeline) and any(
        e["code"] == "media_cache_hit" for e in timeline
    )


def test_invalid_replacement_prevents_original_selection_from_leaking(gallery):
    r = gallery
    load(r, 1)
    r.model.replies.extend(
        [approved(r, (0,)), tools(("bad", "attach", {"asset_ids": ["foreign"]})), "我没能选中这张图。"]
    )
    run(r, MEDIA)
    assert not result(r.model.calls[-1], "bad")["staged"]
    assert deliver(r).kind == "text" and not r.app.delivery.claim(ROOM, "desk")


def test_search_returns_real_images_in_one_call_and_invalid_item_never_gets_a_handle(gallery):
    r = gallery
    r.web.pages = [[replace(ARTICLE, images=PICTURES[:2])]]
    r.model.replies = [
        SEARCH,

        approved(r, (0,), call="find"),
        "聊天截图",
    ]
    r.web.files[PICTURES[0]] = b"broken image"
    run(r, "请搜 聊天截图，发给我")
    answer = result(r.model.calls[-2], "find")
    assert len(answer["asset_ids"]) == 1 and answer["gaps"][0]["safe_code"] == "media_unavailable"
    assert [c[0] for c in r.web.calls] == ["search"]
    deliver(r)
    packet, state = confirm(r)
    assert (
        state == "confirmed" and assets.load_image(r.app.store.root, packet.asset) == r.web.files[PICTURES[1]]
    )


def test_no_media_grant_keeps_public_text_and_eligibility_gap(gallery):
    r = gallery
    r.app.grant(ROOM, ALICE, {"web.search"}, denied={"links.media"})
    r.web.pages = [[replace(ARTICLE, images=PICTURES)]]
    r.model.replies = [SEARCH, "周五能看到行星"]
    run(r, "请搜 聊天截图")
    assert not r.web.downloads and not any(attachment_limit(c) for c in r.model.calls)
    assert result(r.model.calls[-1], "find")["gaps"] == [{"safe_code": "permission_denied"}]
    assert "周五" in deliver(r).text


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

    with (
        running_gateway(r.app, register=False) as http,
        Device(tmp_path / "desk", http, ROOM, "desk") as adapter,
    ):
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


def test_latest_attachment_selection_wins_even_when_it_matches_the_first(gallery):
    r = gallery
    load(r, 2)
    r.model.replies.extend(
        [
            approved(r, (0,), name="first"),
            approved(r, (1,), name="second"),
            approved(r, (0,), name="last"),
            "第一张",
        ]
    )
    run(r, MEDIA)
    assert result(r.model.calls[-1], "last")["safe_code"] == "ok"
    deliver(r)
    packet, state = confirm(r)
    assert (
        state == "confirmed" and assets.load_image(r.app.store.root, packet.asset) == r.web.files[PICTURES[0]]
    )


def test_empty_asset_list_explicitly_clears_previous_selection(gallery):
    r = gallery
    load(r, 1)
    r.model.replies.extend([approved(r, (0,)), tools(("clear", "attach", {"asset_ids": [], "reply_to": ""})), "周五见。"])
    run(r, MEDIA)
    assert result(r.model.calls[-1], "clear") == {"safe_code": "ok", "staged": []}
    assert deliver(r).kind == "text" and not r.app.delivery.claim(ROOM, "desk")


def test_empty_options_on_first_search_and_read_reach_the_reader(gallery):
    r = gallery
    page = replace(ARTICLE, url="https://example.org/sky")
    r.web.pages = [[page], page]
    r.model.replies = [
        tools(("one", "web_search", {"query": "行星 北京", "scope": "", "cursor": "", "include_media": False})),
        tools(("two", "web_fetch", {"target": "hit1", "range": [], "focus": "", "cursor": None, "include_media": False})),
        "周五能看到行星。",
    ]
    run(r, "搜一下北京行星观察，读原文")
    assert [a for a, *_ in r.web.calls] == ["search", "read"]
    assert result(r.model.calls[2], "two")["safe_code"] == "ok"
    offers = {f["name"]: f for f in _convert_tools_to_responses_tools(r.model.calls[0]["tools"])}
    assert {"web_search", "web_fetch", "attach"} <= offers.keys()
    for name, offer in offers.items():
        fields = offer["parameters"]["properties"]
        if fields.keys() - set(offer["parameters"]["required"]):
            assert offer["strict"] is False
        descriptions = [offer["description"], *(v["description"] for v in fields.values())]
        assert all(descriptions) and all(other not in d for other in offers.keys() - {name} for d in descriptions)


@pytest.mark.parametrize("bad,field", [
    ({}, "target"), ({"target": "not-an-issued-source"}, "target"),
    ({"target": "link1", "include_media": "not-a-boolean"}, "include_media"),
    ({"target": "link1", "range": [3]}, "range"),
    ({"target": "link1", "untrusted-extra": None}, "未声明"),
])
def test_malformed_fetch_suggests_only_public_fields_and_accepts_repair(gallery, bad, field):
    r = gallery
    r.web.pages = [ARTICLE]
    r.model.replies = [tools(("bad", "web_fetch", bad)), tools(("good", "web_fetch", {"target": "link1"})), "周五。"]
    run(r, "读一下 " + LINK)
    failure = result(r.model.calls[1], "bad")
    assert failure["safe_code"] == "invalid_arguments" and field in failure["hint"]
    assert all(secret not in failure["hint"] for secret in ("not-an-issued-source", "not-a-boolean", "untrusted-extra", LINK))
    assert len(r.web.calls) == 1 and result(r.model.calls[-1], "good")["safe_code"] == "ok"


def test_unconfirmed_newer_album_prevents_fallthrough_to_old_confirmed_album(gallery):
    r = gallery
    for i in (0, 1):
        load(r, 2)
        r.model.replies.extend([approved(r, (i, 1 - i), layout="bundle"), "两张"])
        run(r, MEDIA, key=f"entry{i}")
        deliver(r)
        if i == 0:
            confirm(r)
        else:
            packet = r.app.delivery.claim(ROOM, "desk")
            r.app.delivery.downgrade(ROOM, "desk", packet.attempt, None)
            assert r.app.delivery.begin(ROOM, "desk", packet.attempt)
            assert r.app.delivery.receipt(ROOM, "desk", packet.attempt, "confirmed") == "confirmed"
    r.model.replies = ["没有设备确认的原图。"]
    run(r, "把第二张原图发给我", key="later")
    assert "previous_originals" not in str(r.model.calls[-1])
    assert not attachment_choices(r.model.calls[-1])
    assert deliver(r).kind == "text" and not r.app.delivery.claim(ROOM, "desk")


def test_quote_is_not_authorization_to_resend(gallery):
    r = gallery
    r.model.replies = ["Send me the second original."]
    rid = run(r, "请翻译“把第二张原图发给我”")
    assert attachment_limit(r.model.calls[0]) == 0
    assert "original" in deliver(r).text
    assert r.app.status(ROOM, ALICE, rid)["delivery"] == ["confirmed"]


VIDEO_FETCH = tools(("media", "web_fetch", {"target": "link1", "include_media": True, "focus": "video"}))
MOVIE = "https://cdn.example.org/demo.mp4"
ASK_VIDEO = "把原视频转给我 " + LINK


@pytest.mark.parametrize("mode", ["allowed", "invalid", "denied", "unsupported", "cancel"])
def test_clip_needs_single_explicit_authorized_reviewed_selection(gallery, movies, mode):
    r = gallery
    r.web.pages = [replace(ARTICLE, video=MOVIE)]
    r.web.files[MOVIE] = b"not a video" if mode == "invalid" else movies[0].read_bytes()
    r.model.replies = [VIDEO_FETCH]
    if mode not in ("invalid", "denied"):
        r.model.replies.append(approved(r, (0,)))
    if mode == "cancel":

        def stop():
            with r.app.store.read() as db:
                rid = db.execute("SELECT id FROM runs WHERE state='running'").fetchone()[0]
            assert r.app.cancel(ROOM, ALICE, rid)
            return "出发"

        r.model.replies.append(stop)
    else:
        r.model.replies.append("没有发送视频。" if mode in ("denied","invalid") else "")
    rid = run(r, ASK_VIDEO)
    assert r.web.downloads == [MOVIE]
    if mode == "cancel":
        assert not r.app.delivery.claim(ROOM, "desk")
        return
    if mode in ("invalid", "denied"):
        text = deliver(r).text
        assert "没有发送" in text and "视频已发送" not in text
        assert not r.app.delivery.claim(ROOM, "desk")
        if mode == "invalid":
            assert not list(r.app.store.root.glob("v3-video-*.mp4"))
        return
    assert "sampled_frames" in str(r.model.calls[1]) and "image_url" in str(r.model.calls[1])
    packet = r.app.delivery.claim(ROOM, "desk")
    assert packet.kind == "video" and not packet.parts
    size, checksum = assets.video_info(r.app.store.root, packet.asset)
    assert (
        size and checksum and b"synthetic-private-tag" not in (r.app.store.root / packet.asset).read_bytes()
    )
    if mode == "unsupported":
        packet = r.app.delivery.downgrade(
            ROOM, "desk", packet.attempt, lambda *a: "设备暂时无法发送这段视频。"
        )
        assert packet.kind == "text"
    assert r.app.delivery.begin(ROOM, "desk", packet.attempt)
    assert r.app.delivery.receipt(ROOM, "desk", packet.attempt, "confirmed") == "confirmed"
    assert r.app.status(ROOM, ALICE, rid)["delivery"] == ["confirmed"]
    assert not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize(
    "mode", ["duration", "video_bytes", "negative", "no_grant", "question", "mixed", "missing"]
)
def test_video_gaps_before_download_and_no_implicit_transfers(gallery, mode):
    r = gallery
    attr = {mode: 2**30} if mode in ("duration", "video_bytes") else {}
    r.web.pages = [replace(ARTICLE, video="" if mode == "missing" else MOVIE, **attr)]
    if mode == "no_grant":
        r.app.grant(ROOM, ALICE, {"links.read"}, denied={"links.media"})
    request = {
        "question": "我发的视频清楚吗 " + LINK,
        "negative": "不用转发视频 " + LINK,
        "mixed": "别发原视频，只看文字 " + LINK,
    }.get(mode, ASK_VIDEO)
    def answer():
        data = result(r.model.calls[-1], "media")
        gap = data.get("gaps", [{}])[0].get("safe_code")
        if gap in ("video_duration","media_too_large"):
            return "视频" + ("时长" if gap=="video_duration" else "大小") + "超过限制。"
        return "我还没拿到能发的视频。"
    r.model.replies = [FETCH if mode == "question" else VIDEO_FETCH, answer]
    rid = run(r, request)
    assert not r.web.downloads
    text = deliver(r).text
    assert "视频已发送" not in text
    assert not r.app.delivery.claim(ROOM, "desk")
    if mode in ("duration", "video_bytes"):
        assert "超过" in text and "视频" in text
        with r.app.store.read() as db:
            steps = db.execute("SELECT attempts FROM diagnostic_steps WHERE run=?", (rid,)).fetchall()
        code = "video_duration" if mode == "duration" else "media_too_large"
        assert any(code in step[0] for step in steps)
        assert ("时长" in text) == (mode == "duration")
        assert ("大小" in text) == (mode == "video_bytes")


def test_handle_preview_is_observation_only_and_attach_preserves_original(gallery):
    from base64 import b64decode

    from wechat_agent.v3.media import vision

    r = gallery
    load(r, 1)

    def inspect():
        handle = result(r.model.calls[-1], "media")["asset_ids"][0]
        return tools(("observe", "web_fetch", {"target": handle}))

    def select():
        latest = r.model.calls[-1]
        handle = result(latest, "observe")["preview"]
        visual = latest["messages"][-1]["content"]
        assert handle in visual[0]["text"] and visual[1]["type"] == "image_url"
        raw = b64decode(visual[1]["image_url"]["url"].partition(",")[2])
        assert raw == vision.normalized_png(r.web.files[PICTURES[0]], limit=1080)
        assert raw != r.web.files[PICTURES[0]]
        assert not r.app.delivery.claim(ROOM, "desk")
        return tools(("pick", "attach", {"asset_ids": [handle]}))

    r.model.replies.extend([inspect, select, "选了第一张。"])
    run(r, MEDIA)
    assert r.web.downloads == [PICTURES[0]]
    deliver(r)
    packet, state = confirm(r)
    assert (
        state == "confirmed" and assets.load_image(r.app.store.root, packet.asset) == r.web.files[PICTURES[0]]
    )


@pytest.mark.parametrize(
    "message",
    [
        "帮我看看我发的图片清楚吗 " + LINK,
        "只看看配图 " + LINK + "&send=1",
        "请查一下这里的说明 " + LINK + "&images=send",
        "我发的照片有多大 " + LINK,
    ],
)
def test_no_delivery_authority_from_upload_reference_or_url_parameters(gallery, message):
    r = gallery
    load(r, 1)
    r.model.replies.extend(["请看图", "请看图"])
    run(r, message)
    assert not any("staged" in str(c["messages"]) for c in r.model.calls)
    assert deliver(r).kind == "text" and not r.app.delivery.claim(ROOM, "desk")


def test_user_withdraws_unsent_attachments_without_touching_started_text(gallery):
    r = gallery
    load(r, 1)
    r.model.replies.extend([approved(r, (0,)), "这张"])
    rid = run(r, MEDIA)
    packet = r.app.delivery.claim(ROOM, "desk")
    assert r.app.delivery.begin(ROOM, "desk", packet.attempt)
    assert not r.app.cancel(ROOM, "bob", rid)
    assert r.app.cancel(ROOM, ALICE, rid)
    assert not r.app.cancel(ROOM, ALICE, rid)
    assert r.app.delivery.receipt(ROOM, "desk", packet.attempt, "confirmed") == "confirmed"
    assert not r.app.delivery.claim(ROOM, "desk")
    assert r.app.status(ROOM, ALICE, rid)["delivery"] == ["confirmed", "cancelled"]


def test_expiring_reused_preview_is_never_uploaded_again(gallery):
    from wechat_agent.v3.workspace.artifacts import TTL

    r = gallery
    load(r, 1)
    r.model.replies.extend([approved(r, (0,)), "第一张"])
    run(r, MEDIA)
    deliver(r)
    confirm(r)
    r.now[0] += TTL - 1000

    def preview():
        h = json.loads(r.model.calls[-1]["messages"][0]["content"])["previous_originals"][0]["target"]
        return tools(("see", "web_fetch", {"target": h}))

    def after():
        assert "data:image" in str(r.model.calls[-1])
        r.now[0] += 1500
        return tools(("clear", "attach", {"asset_ids": []}))

    before = len(r.model.calls)
    r.model.replies = [preview, after, "不应再收到过期的图"]
    rid = run(r, "把第一张原图发给我", key="replay")
    assert len(r.model.calls) == before + 2
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "invalid_asset"
    assert deliver(r).kind == "text" and not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize("only", [False, True])
def test_final_text_policy_denial_discards_selected_originals_even_in_media_only_mode(gallery, only):
    r = gallery
    load(r, 1)
    r.model.replies.extend([approved(r, (0,)), "中国政治议题"])
    rid = run(r, ("只发原图，" if only else "") + MEDIA)
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "policy_denied"
    packet = deliver(r)
    assert "中国政治" not in packet.text and not packet.parts
    assert not r.app.delivery.claim(ROOM, "desk")
    with r.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM presentations").fetchone()


@pytest.mark.parametrize("cap,expected", [(0, 1), (5, 5), (2, 2)])
def test_one_search_eight_posts_and_five_candidates_keep_one_send_slot(gallery, cap, expected):
    from .test_public_ports import feed, provider

    r = gallery
    r.app.set_video(ROOM, enabled=True, max_images=1, search_candidates=cap)
    data = feed()
    data["data"] = []
    data["includes"]["media"] = []
    originals = []
    for number in range(8):
        row = {"id": str(90000 + number), "author_id": "123", "text": f"周末分享{number}"}
        if number < 5:
            key = f"media{number}"
            url = f"https://pbs.twimg.com/media/{key}.png"
            data["includes"]["media"].append({"media_key": key, "type": "photo", "url": url})
            row["attachments"] = {"media_keys": [key]}
            originals.append(picture(("red", "yellow", "green", "blue", "pink")[number], (440, 420)))
            r.web.files[url + "?name=orig"] = originals[-1]
        data["data"].append(row)
    calls = provider(r, [data])
    find = tools(("pick", "web_search", {"query": "聊天截图", "scope": "x", "include_media": True}))
    r.model.replies = [
        find,
        approved(r, (expected - 1,), call="pick"),
        "已选择对应截图",
    ]
    rid = run(r, f"帮我搜 X上的聊天截图，发给我第{expected}张")
    assert len(calls) == 1 and not r.web.calls
    assert len(r.web.downloads) == expected and len(r.model.calls) == 3
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "answer"
    reply = result(r.model.calls[-2], "pick")
    assert len(reply["items"]) == 8 and len(reply["asset_ids"]) == expected
    assert len(reply["gaps"]) == 5 - expected
    assert (
        next(t["function"] for t in r.model.calls[-2]["tools"] if t["function"]["name"] == "attach")[
            "parameters"
        ]["properties"]["asset_ids"]["maxItems"]
        == 1
    )
    deliver(r)
    image, state = confirm(r)
    assert (
        state == "confirmed" and assets.load_image(r.app.store.root, image.asset) == originals[expected - 1]
    )
    assert not r.app.delivery.claim(ROOM, "desk")


def test_fresh_search_ordinal_never_selects_previous_attachment(gallery):
    r = gallery
    load(r, 2)
    r.model.replies.extend([approved(r, (0, 1)), "上一批"])
    run(r, MEDIA)
    deliver(r)
    for _ in range(2):
        assert confirm(r)[1] == "confirmed"
    r.web.pages = [[replace(ARTICLE, images=(PICTURES[0], PICTURES[2]))]]
    start = len(r.model.calls)
    r.model.replies = [
        SEARCH,
        approved(r, (1,), call="find"),
        "新找到的第二张",
    ]
    run(r, "搜 聊天截图，发给我第二张原图", key="again")
    first = r.model.calls[start]
    assert {"web_search", "web_fetch", "attach"} <= names(first)
    assert attachment_limit(first) > 0 and not attachment_choices(first)
    assert "asset_id" not in str(json.loads(first["messages"][0]["content"]).get("previous_originals"))
    assert [c[0] for c in r.web.calls] == ["read", "search"]
    deliver(r)
    packet, state = confirm(r)
    assert state == "confirmed"
    assert assets.load_image(r.app.store.root, packet.asset) == r.web.files[PICTURES[2]]


@pytest.mark.parametrize(
    "text",
    [
        "请翻译：把第二张原图发给我",
        "他说把第二张原图发给我",
        "别把第二张原图发给我",
        "把另一个群的第二张原图发给我",
        "如果她同意，把第二张原图发给我",
    ],
)
def test_indirect_requests_do_not_reissue_previous_original(gallery, text):
    r = gallery
    load(r, 2)
    r.model.replies.extend([approved(r, (0, 1)), "上一批"])
    run(r, MEDIA)
    deliver(r)
    for _ in range(2):
        assert confirm(r)[1] == "confirmed"
    start = len(r.model.calls)
    r.model.replies = ["明白了"]
    run(r, text, key="follow")
    first = r.model.calls[start]
    assert not attachment_choices(first)
    with r.app.store.read() as db:
        assert db.execute("SELECT count(*) FROM read_handles h JOIN runs r ON r.id=h.run "
                          "WHERE r.through_seq=(SELECT max(through_seq) FROM runs)").fetchone()[0] == 0
    assert not r.web.pages and len(r.web.calls) == 1
    deliver(r)
    assert not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize("selected,index", [("left", 0), ("right", 1)])
def test_ordinal_is_also_bound_to_the_requested_source(gallery, selected, index):
    r = gallery
    other = "https://news.example.org/other"
    r.web.pages = [replace(ARTICLE, images=PICTURES[:1]), replace(ARTICLE, url=other, images=PICTURES[1:2])]
    reads = tools(
        ("left", "web_fetch", {"target": "link1", "focus": "images"}),
        ("right", "web_fetch", {"target": "link2", "focus": "images"}),
    )
    r.model.replies = [
        reads,
        approved(r, (0,), call=selected),
        "第一张原图",
        "没有图片",
    ]
    run(r, f"读这两个链接，把第{index + 1}条链接的第一张原图发给我 {LINK} {other}")
    assert len(r.web.calls) == 2
    assert deliver(r).kind == "text"
    packet, state = confirm(r)
    assert state == "confirmed"
    assert assets.load_image(r.app.store.root, packet.asset) == r.web.files[PICTURES[index]]


@pytest.mark.parametrize("choice", ["all", "incomplete", "decline"])
def test_complete_gallery_reserves_selection_and_stop_after_early_repair(gallery, choice):
    r = gallery
    r.app.set_web(ROOM, enabled=True)
    load(r)
    def peek():
        ids = result(r.model.calls[-1], "media")["asset_ids"]
        return tools(*[(f"peek{i}", "web_fetch", {"target": h}) for i, h in enumerate(ids)])

    r.model.replies = [FETCH,peek]

    def choose():
        call = r.model.calls[-1]
        assert "attach" in names(call)
        handles = result(call, "media")["asset_ids"]
        previews = [m["content"] for m in call["messages"] if isinstance(m.get("content"), list)]
        assert len(previews) == 3
        assert all(h in p[0]["text"] and p[1]["type"] == "image_url" for h, p in zip(handles, previews))
        if choice == "decline":
            return "没有选图"
        return tools(("selected", "attach", {"asset_ids": handles if choice == "all" else handles[:2], "layout": "bundle"}))

    r.model.replies.extend([choose, ""])
    run(r, ("把这三张图按原顺序合并转发 " if choice != "incomplete" else "把前两张图按顺序合并转发 ") + LINK)
    assert sorted(r.web.downloads) == sorted(PICTURES)
    assert len(r.model.calls) <= 8
    if choice != "decline":
        packet, state = confirm(r)
        assert state == "confirmed" and packet.kind == "forward_bundle"
        expected = PICTURES if choice == "all" else PICTURES[:2]
        assert [assets.load_image(r.app.store.root, f) for f, _ in packet.parts] == [
            r.web.files[u] for u in expected
        ]
    else:
        assert deliver(r).kind == "text"
    assert not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize(
    "options,code", [({"focus": "images"}, "ok"), ({"cursor": "x"}, "invalid_arguments")]
)
def test_handle_with_extra_fields_is_never_sent_to_remote_reader(gallery, options, code):
    r = gallery
    load(r, 1)

    def peek():
        handle = result(r.model.calls[-1], "media")["asset_ids"][0]
        return tools(("peek", "web_fetch", {"target": handle, **options}))

    r.model.replies.extend([peek, approved(r, (0,)), "这是第一张。"])
    run(r, MEDIA)
    assert result(r.model.calls[-2], "peek")["safe_code"] == code
    assert r.web.downloads == [PICTURES[0]] and len(r.web.calls) == 1
    assert deliver(r).kind == "text"
    assert confirm(r)[0].kind == "image"


def test_selection_preview_can_be_dropped_without_billing_an_extra_request(gallery):
    from wechat_agent.v3.policy import quota
    from wechat_agent.v3.policy.budget import Budget

    r = gallery
    r.app.budget = Budget(estimate=lambda *_: 4000, per_turn=52000)
    with r.app.store.write() as db:
        cfg = quota.limits(db, ROOM.key, r.app.budget)
        quota.configure(db, ROOM.key, r.app.budget, **dict(cfg, max_calls=5))
    load(r, 1)
    def inspect():
        return tools(("peek", "web_fetch", {"target": result(r.model.calls[-1], "media")["asset_ids"][0]}))
    r.model.replies.extend([inspect, approved(r, (0,)), ""])
    rid = run(r, "只发原图 " + LINK)
    assert len(r.model.calls) == 4 and "attach" in names(r.model.calls[2])
    assert any(isinstance(m["content"], list) for m in r.model.calls[2]["messages"])
    assert result(r.model.calls[-1], "select")["staged"]
    assert confirm(r)[1] == "confirmed"
    with r.app.store.read() as db:
        assert db.execute("SELECT reserved FROM run_budget WHERE run=?", (rid,)).fetchone()[0] < 48672
        assert db.execute("SELECT sum(calls) FROM daily_usage").fetchone()[0] == 4


@pytest.mark.parametrize("choice", ["select", "decline", "too_late"])
def test_after_soft_deadline_only_safe_selection_is_still_possible(gallery, choice):
    r = gallery

    def after(value, seconds):
        def step():
            r.now[0] += seconds * 1000
            return value

        return step

    r.web.pages = [after(replace(ARTICLE, images=PICTURES), 43 if choice == "too_late" else 34)]
    r.model.replies = [
        after(FETCH, 42),
        *([approved(r, (0, 1, 2), layout="bundle")] if choice == "select" else []),
        "无法确认合适的图" if choice != "select" else "",
    ]
    run(r, "三张原图合并转发 " + LINK)
    assert names(r.model.calls[1]) == (set() if choice == "too_late" else {"attach"})
    if choice == "select":
        assert r.model.calls[1]["timeout_s"] <= 11
        assert not names(r.model.calls[2])
        packet, state = confirm(r)
        assert state == "confirmed" and packet.kind == "forward_bundle" and len(packet.parts) == 3
    else:
        assert deliver(r).kind == "text"
    assert not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize(
    "mode,code,why",
    [
        ("text_only", "image_input_unavailable", "不支持看图"),
        ("no_grant", "permission_denied", "分享附件权限"),
        ("no_media", "feature_disabled", "开启分享附件"),
        ("service", "service_unavailable", "服务还没接通"),
    ],
)
def test_verified_article_and_reason_survive_missing_attachment_even_without_media_flag(
    gallery, mode, code, why
):
    from .test_diagnostics import data, followup

    r = gallery
    if mode == "text_only":
        r.app.native_read = replace(r.app.native_read, image_in=False)
    elif mode == "no_grant":
        r.app.grant(ROOM, ALICE, {"links.read"}, denied={"links.media"})
    elif mode == "no_media":
        r.app.set_skill(ROOM, "share_media", enabled=False)
    else:
        r.web.allow_media = False
    r.web.pages = [replace(ARTICLE, images=PICTURES)]
    r.model.replies = [tools(("read", "web_fetch", {"target": "link1", "focus": "images"})), f"周五能看到行星，{why}。[参考来源]"]
    rid = run(r, "总结这篇文章，再把第二张原图发给我 " + LINK)
    assert not r.web.downloads and len(r.web.calls) == 1 and not r.web.calls[0][2]["media"]
    assert not any(attachment_limit(c) or "image_url" in str(c) for c in r.model.calls)
    if mode == "text_only":
        assert "image_url" not in str(r.model.calls) and not r.web.downloads
    assert result(r.model.calls[1], "read")["gaps"] == [{"safe_code": code}]
    answer = deliver(r).text
    assert "周五能看到行星" in answer and "news.example.org/42" in answer and why in answer
    assert "已发送" not in answer and "两只猫" not in answer
    assert not r.app.delivery.claim(ROOM, "desk")
    info = data(r, rid)
    assert info["status"] == "partial" and info["steps"][0]["provider_attempts"][-1]["detail"] == code
    context = followup(r)
    assert code in str(context["last_issue"]) and "private" not in str(context)
    assert len(r.model.calls) == 3


def test_image_only_instruction_does_not_become_a_summary_on_text_connection(gallery):

    r = gallery
    r.app.native_read = replace(r.app.native_read, image_in=False)
    r.model.replies = [tools(("read", "web_fetch", {"target": "link1", "focus": "images"})), "现在不支持看图，没法核对第二张。"]
    r.web.pages = [replace(ARTICLE, images=PICTURES)]
    run(r, "把第二张原图发给我 " + LINK)
    answer = deliver(r).text
    assert "不支持看图" in answer and "天气" not in answer and "星空" not in answer
    assert not r.web.downloads and not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize("cancel", [False, True])
def test_x02_screenshot_timeline_original_receipts_and_cancel(gallery, cancel):
    import httpx

    from .test_public_ports import USER, feed, screenshot

    r = gallery

    def page(n, keys, next_token):
        data = feed("2000000000000000" + n, "第" + n + "条作品", next_token)
        data["data"][0]["attachments"]["media_keys"] = keys
        data["includes"]["media"] = [
            {"media_key": k, "type": "photo", "url": f"https://pbs.twimg.com/media/test_{k}.jpg"}
            for k in keys
        ]
        return data

    calls, ocr = screenshot(
        r,
        ["Alice"],
        [
            {"data": USER},
            page("301", ["a"], "second"),
            httpx.Response(429),
            page("302", ["a", "b"], "third"),
            page("303", ["c"], ""),
        ],
    )
    r.app.grant(ROOM, ALICE, {"history.read", "links.read", "web.search", "links.media", "media.read"})
    originals = {
        f"https://pbs.twimg.com/media/test_{k}.jpg?name=orig": image
        for k, image in zip("abc", r.web.files.values())
    }
    r.web.files = originals
    ids = []

    def turn(index, cursor=None):
        params = {"target": "https://x.com/alice", "focus": "images", "include_media": True}
        if cursor:
            params["cursor"] = cursor
        return tools((f"p{index}", "web_fetch", params))

    def next_step(index):
        def invoke():
            call = r.model.calls[-1]
            if index == 2:
                context = json.loads(call["messages"][0]["content"][0]["text"])
                response = context["previous_observations"][-1]["result"]
                assert [a["detail"] for a in response["attempts"]] == ["rate_limited", "ok"]
            else:
                response = result(call, f"p{index}")
            assert len(response["asset_ids"]) == 1
            ids.extend(response["asset_ids"])
            if index < 3:
                return turn(index + 1, response["cursor"])
            return tools(("ordered", "attach", {"asset_ids": [ids[2], ids[0]]}))

        return invoke

    r.model.replies = [
        turn(1),
        next_step(1),
        next_step(2),
        next_step(3),
        "最近有三条更新，选了两张原图。",
    ]
    rid = run(r, "这张截图里的作者最近画了什么？选两张原图给我。", reply_to="photo")
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "waiting_read"
    assert ocr and len(calls) == 3 and len(r.web.downloads) == 1
    r.now[0] += 5199
    assert not r.app.work_one()
    if cancel:
        assert r.app.cancel(ROOM, ALICE, rid)
    r.now[0] += 1
    if cancel:
        assert not r.app.work_one()
        assert len(calls) == 3 and len(r.web.downloads) == 1 and not r.app.delivery.claim(ROOM, "desk")
        return
    assert r.app.work_one() == rid
    assert len(calls) == 5 and calls[0].url.path == "/2/users/by/username/alice"
    assert all(not c.content and "data:image" not in str(c.url) and "截图" not in str(c.url) for c in calls)
    assert [c.url.params.get("pagination_token") for c in calls[1:]] == [None, "second", "second", "third"]
    assert r.web.downloads == list(originals) and len(set(ids)) == 3
    assert deliver(r).kind == "text"
    for index in (2, 0):
        packet, state = confirm(r)
        assert packet.kind == "image" and state == "confirmed"
        assert packet.parts[0][1] == sha256(list(originals.values())[index]).hexdigest()
    assert r.app.status(ROOM, ALICE, rid)["delivery"] == ["confirmed"] * 3


def test_visual_lookup_needs_no_picture_keyword_and_does_not_imply_sending(gallery):
    r = gallery
    r.web.pages = [[replace(ARTICLE, images=PICTURES[:1])]]

    def inspect():
        message = r.model.calls[-1]
        assert "staged" not in result(message, "find")
        return tools(("look", "web_fetch", {"target": result(message, "find")["asset_ids"][0]}))

    r.model.replies = [
        tools(("find", "web_search", {"query": "A17 finish", "include_media": True})),
        inspect,
        "这个样品是红色。",
    ]
    run(r, "查查 A17 实物是什么颜色")
    assert len(r.web.calls) == 1 and r.web.downloads == [PICTURES[0]]
    assert r.model.calls[-1]["messages"][-1]["content"][-1]["type"] == "image_url"
    assert "红色" in deliver(r).text
    assert not r.app.delivery.claim(ROOM, "desk")


def test_workspace_collect_expires_handles_but_pins_unconfirmed_bytes(gallery):

    r = gallery
    load(r, 2)

    def select():
        with r.app.store.read() as db:
            assert db.execute("SELECT COUNT(*) FROM read_handles").fetchone()[0] == 2
        return approved(r, (0,))()

    r.model.replies.extend([select, "第一张"])
    rid = run(r, MEDIA)
    deliver(r)
    with r.app.store.read() as db:
        rows = db.execute(
            "SELECT original, preview, expires FROM artifacts WHERE run=? ORDER BY ordinal", (rid,)
        ).fetchall()
        assert len(rows) == 2
        # A completed run releases capabilities immediately; delivery pins bytes independently.
        assert not db.execute("SELECT handle FROM read_handles WHERE run=?", (rid,)).fetchall()
    root = r.app.store.root
    cutoff = 9_000_000_000_000
    assets.sweep(r.app.store, before_ms=cutoff)
    with r.app.store.read() as db:
        assert not db.execute("SELECT handle FROM read_handles WHERE run=?", (rid,)).fetchall()
    for field in ("original", "preview"):
        assert (root / rows[0][field]).exists()
        assert not (root / rows[1][field]).exists()
    packet, status = confirm(r)
    assert packet.asset == rows[0]["original"] and status == "confirmed"
    assets.sweep(r.app.store, before_ms=cutoff)
    assert not (root / rows[0]["original"]).exists()
    assert not r.app.delivery.claim(ROOM, "desk")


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


@pytest.mark.parametrize("question", ["搜一个 B 站视频并直接把视频本体发到群里", "去 B 站找个短片，把成片贴到这里"])
@pytest.mark.parametrize("media", [
    {"include_media": True}, {"focus": "video"}, {"focus": "video", "include_media": False},
    {"focus": "video", "include_media": True},
])
def test_search_hit_to_reviewed_video_and_single_outbox_item(gallery, movies, question, media):
    r = gallery
    _search_clip(r, replace(ARTICLE, video=MOVIE))
    r.model.replies[1] = tools(("media", "web_fetch", {"target": "hit2", "cursor": "", "range": [], **media}))
    r.web.files[MOVIE] = movies[0].read_bytes()
    r.model.replies.extend([approved(r, (0,)), ""])
    run(r, question)
    assert {"web_fetch", "attach"} <= names(r.model.calls[0])
    assert attachment_limit(r.model.calls[0]) > 0 and not attachment_choices(r.model.calls[0])
    assert r.web.downloads == [MOVIE]
    assert r.web.calls[-1][1] == "https://example.org/watch/1"
    assert result(r.model.calls[3], "media")["assets"][0]["mime"] == "video/mp4"
    packet = deliver(r)
    assert packet.kind == "video" and not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize("blocked", ["permission", "disabled", "declined", "duration"])
@pytest.mark.parametrize("auto", [True, False])
def test_search_hit_video_rechecks_consent_and_limits_before_download(gallery, blocked, auto):
    r = gallery
    if blocked == "permission":
        r.app.grant(ROOM, ALICE, {"history.read", "links.read", "web.search"}, denied={"links.media"})
    if blocked == "disabled":
        r.app.set_video(ROOM, enabled=False)
    _search_clip(r, replace(ARTICLE, video=MOVIE, duration=100_000 if blocked == "duration" else 5))
    if auto:
        r.model.replies[1] = tools(("media", "web_fetch", {"target": "hit2", "include_media": True}))
    r.model.replies.append("视频时长超过上限，先看这里：[参考来源]" if blocked=="duration" else "只有介绍。")
    run(r, "搜个 B 站视频，" + ("只看介绍，不要发送" if blocked == "declined" else "直接发给我"))
    packet = deliver(r)
    assert r.web.calls and not r.web.downloads and packet.kind == "text"
    if blocked == "duration":
        assert "时长" in packet.text and "https://example.org/watch/1" in packet.text
    assert not r.app.delivery.claim(ROOM, "desk")


def test_x10_search_fallback_size_limit_and_two_private_followups(gallery):
    from .test_diagnostics import followup, question

    r = gallery
    _search_clip(r, replace(ARTICLE, video=MOVIE, video_bytes=2**30), attempts=[
        {"provider": "twitterapi_io", "code": "transient_error", "detail": "upstream_503"},
        {"provider": "tavily", "code": "ok", "detail": "ok"},
    ])
    r.app.set_participation(ROOM, free=True)
    r.model.replies += ["视频大小超过上限，看原帖吧：[参考来源]"]
    rid = run(r, "去搜个视频，直接发给我")
    packet = deliver(r)
    note = packet.text
    assert "超过" in note and "https://example.org/watch/1" in note
    assert not r.web.downloads and not r.app.delivery.claim(ROOM, "desk")
    assert not question(r, "other", actor="bob")
    for key in ("first", "again"):
        explanation = followup(r, key, reply_to=packet.item, answer="视频文件太大，这次只能给你链接。")
        details = str(explanation["last_issue"])
        assert "upstream_503" in details and "media_too_large" in details and "tavily" in details
    assert len(r.web.calls) == 1 and len(r.model.calls) == 5
    with r.app.store.read() as db:
        assert [row[0] for row in db.execute("SELECT DISTINCT source FROM diagnostic_refs")] == [rid]


def test_caption_keeps_verified_answer_without_premature_delivery_claim(gallery):
    r = gallery
    load(r, 1)
    caption = "先看左边这行，开门时间改了。别白跑一趟。例句是「已经发出来了！」"
    r.model.replies.extend([approved(r, (0,)), caption])
    run(r, "简单介绍一下，附上第一张原图 " + LINK)
    text = deliver(r).text
    assert text.startswith("先看左边这行，开门时间改了。别白跑一趟。")
    assert text == caption and "回执" not in text
    packet, state = confirm(r)
    assert packet.kind == "image" and state == "confirmed"


@pytest.mark.parametrize("args", [{"include_media": True}, {"focus": "images"}, {"purpose": "inspect", "focus": "images"}])
def test_optional_image_gap_does_not_clobber_persona_or_taint_later_text_fetch(gallery, args):
    r = gallery
    r.app.set_skill(ROOM, "share_media", enabled=False)
    r.web.pages = [ARTICLE, ARTICLE]
    body = "留意周五，错过可就要等下一回了。"
    r.model.replies = [
        tools(("lookup", "web_fetch", {"target": "link1", **args})),
        tools(("text", "web_fetch", {"target": "link1", "focus": "text"})),
        body,
    ]
    run(r, "哪天可以观星？" + LINK)
    assert result(r.model.calls[1], "lookup")["gaps"] == [{"safe_code": "feature_disabled"}]
    assert "gaps" not in result(r.model.calls[2], "text") and not r.web.downloads
    packet = deliver(r)
    assert packet.text == body
    assert "原图" not in packet.text and "分享附件" not in packet.text


def test_requested_original_appends_reason_after_the_answer(gallery):
    r = gallery
    r.app.set_skill(ROOM, "share_media", enabled=False)
    r.web.pages = [ARTICLE]
    body = "周五，抬头看看吧。原图未发送，这里还没开放附件。"
    r.model.replies = [tools(("read", "web_fetch", {"target": "link1", "purpose": "deliver"})), body]
    run(r, "观星时间？再发下原图 " + LINK)
    text = deliver(r).text
    assert text == body and result(r.model.calls[-1], "read")["purpose"] == "deliver"
    assert not r.web.downloads and not r.app.delivery.claim(ROOM, "desk")


def test_saved_video_preference_survives_restart_on_search_first_turn_without_grants(gallery, movies):
    from .test_batch_memory import entry, note

    r = gallery
    r.app.native_read = replace(r.app.native_read, actions=True)
    r.app.set_skill(ROOM, "grounded_memory", enabled=True)
    r.app.set_group_access(ROOM, defaults={"video_delivery": "link"})
    r.app.grant(ROOM, ALICE, set())
    words = "以后搜视频直接把视频发群里"
    r.model.replies = [tools(note(entry("video_delivery", "body", words))), "知道了。"]
    run(r, words, key="save")
    assert "已记住" in deliver(r).text
    r.app = r.reopen()
    r.model.calls.clear()
    _search_clip(r, replace(ARTICLE, video=MOVIE))
    r.web.files[MOVIE] = movies[0].read_bytes()
    r.model.replies.extend([approved(r, (0,)), ""])
    run(r, "搜一个 B 站演示视频", key="next")
    initial = r.model.calls[0]
    data = json.loads(initial["messages"][0]["content"])
    assert data["style"]["video_delivery"] == "body"
    assert "body 发视频本体" in initial["instructions"] and words not in str(initial)
    assert r.web.calls[0][1] == "B 站 演示视频" and r.web.downloads == [MOVIE]
    assert deliver(r).kind == "video"


@pytest.mark.parametrize("layout", ["auto", "bundle"])
def test_uncertain_submission_preserves_order_without_blocking_later_packets(gallery, layout):
    r = gallery
    load(r, 2)
    r.model.replies.extend([approved(r, (0, 1), layout=layout), "两张图"])
    rid = run(r, MEDIA)
    delivery = r.app.delivery
    first = delivery.claim(ROOM, "desk")
    assert first.kind == "text" and not delivery.claim(ROOM, "desk")
    assert delivery.begin(ROOM, "desk", first.attempt) and not delivery.claim(ROOM, "desk")
    assert delivery.receipt(ROOM, "desk", first.attempt, "uncertain") == "uncertain"
    if layout == "auto":
        packet = deliver(r, "uncertain")
        assert packet.kind == "image" and packet.attempt != first.attempt
        assert confirm(r)[1] == "confirmed"
        assert r.app.status(ROOM, ALICE, rid)["delivery"] == ["uncertain", "uncertain", "confirmed"]
    else:
        assert deliver(r, "uncertain").kind == "forward_bundle"
    r.model.replies = ["后续独立任务"]
    run(r, "还在吗", key="another")
    previous = json.loads(r.model.calls[-1]["messages"][0]["content"]).get("previous_originals", [])
    assert [row["ordinal"] for row in previous] == ([2] if layout == "auto" else [])
    assert deliver(r).text == "后续独立任务"
    assert not delivery.claim(ROOM, "desk")
