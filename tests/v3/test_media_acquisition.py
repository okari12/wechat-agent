"""Public media from independent search results through verified Workspace delivery."""

import json
from dataclasses import replace
from io import BytesIO
from itertools import pairwise

import httpx
import pytest
from PIL import Image

from wechat_agent.v3.media import library
from wechat_agent.v3.web import browser
from wechat_agent.v3.web.http import Unsafe
from wechat_agent.v3.web.media import original_image
from wechat_agent.v3.workspace import assets

from .native_support import ARTICLE, LINK, result, run, tools
from .support import ROOM, deliver
from .test_controlled_browser import browse, browser_trial
from .test_media import picture
from .test_public_ports import Tavily, provider
from .test_public_reader import BODY, HOST, reader
from .test_read_assets import FETCH, MEDIA, MOVIE, PICTURES, SEARCH, approved
from .test_read_assets import gallery as gallery  # noqa: PLC0414 - shared pytest fixture
from .test_video import movies as movies  # noqa: PLC0414 - shared pytest fixture


def ledger(r, rid):
    with r.app.store.read() as db:
        return [tuple(row) for row in db.execute(
            "SELECT target,reserved FROM media_reads WHERE s=? AND run=? ORDER BY rowid", (ROOM.key, rid)
        )]


class NotAnImage(httpx.SyncByteStream):
    def __iter__(self):
        raise AssertionError("A non-image Content-Type must be discarded before consuming the body")


def image_port(r, serve, *responses):
    r.app.web = r.web = reader(serve, allow_media=True)
    return provider(r, list(responses), cls=Tavily)


def test_tavily_refills_six_failures_including_html_and_only_charges_usable_bytes(gallery):
    sites = [f"https://photos.example/{i}.png" for i in range(7)]
    good = picture("blue")
    paths = []

    def serve(req):
        path = req.url.path
        paths.append(path)
        if path == "/0.png":
            return httpx.Response(200, headers={"Content-Type": "text/html; charset=utf-8"}, stream=NotAnImage())
        if path == "/1.png":
            return httpx.Response(403)
        return httpx.Response(200, headers={"Content-Type": "image/png"},
                              content=good if path == "/6.png" else b"broken" * 2800)

    calls = image_port(gallery, serve, {"images": [*sites[:6], sites[0], {"url": sites[-1]}], "results": []})
    gallery.model.replies = [SEARCH, approved(gallery, (0,), call="find"), "只核实到一张，另外两张没找到。"]
    rid = run(gallery, "请搜索三张不同品种的猫照片发到群里")
    assert len(calls) == 1 and json.loads(calls[0].content)["include_images"] is True
    assert sorted(paths) == [f"/{i}.png" for i in range(7)]
    answer = result(gallery.model.calls[1], "find")
    assert answer["safe_code"] == "ok" and len(answer["asset_ids"]) == 1
    assert len(answer["gaps"]) == 6 and answer["gaps"][0]["safe_code"] == "media_unreadable"
    assert answer["assets"][0]["ref"] == "images" and not answer["items"]
    assert "部分" in answer["hint"] and sites[-1] not in str(answer)
    assert [size for _, size in ledger(gallery, rid)] == [len(good)]
    assert "只核实到一张" in deliver(gallery).text and deliver(gallery).kind == "image"
    assert not gallery.app.delivery.claim(ROOM, "desk")


def test_tavily_uses_new_image_mode_after_known_text_response_then_reads_the_page(gallery):
    hit = {"title": "相册", "url": HOST, "content": BODY}
    raw = picture("green")
    paths = []

    def serve(req):
        path = req.url.path
        paths.append(path)
        if path == "/post":
            return httpx.Response(200, text=f'<article><p>{BODY}</p><img src="/found.png"></article>',
                                  headers={"Content-Type": "text/html"})
        if path == "/found.png":
            return httpx.Response(200, content=raw, headers={"Content-Type": "image/png"})
        return httpx.Response(403)

    calls = image_port(gallery, serve, {"results": [hit], "images": [PICTURES[2]]},
                       {"results": [hit], "images": [PICTURES[0]]})
    gallery.model.replies = [
        tools(("text", "web_search", {"query": "聊天截图"})), SEARCH,
        tools(("media", "web_fetch", {"target": "hit1", "focus": "images"})), approved(gallery, (0,)), "",
    ]
    rid = run(gallery, "请搜聊天截图，把图片发过来")
    assert [json.loads(c.content)["include_images"] for c in calls] == [False, True]
    assert paths == ["/red.png", "/post", "/found.png"]
    assert "补搜" in result(gallery.model.calls[2], "find")["hint"]
    assert [size for _, size in ledger(gallery, rid)] == [len(raw)]
    assert deliver(gallery).kind == "image"


def decorated(fmt):
    img = Image.new("RGB", (48, 27), "red")
    output = BytesIO()
    if fmt in ("JPEG", "PNG"):
        exif = Image.Exif()
        exif[274] = 6
        exif[34853] = {1: "N", 2: (1, 2, 3)}
        img.save(output, fmt, exif=exif, xmp=b"private_metadata")
    else:
        img.save(output, fmt, save_all=True, append_images=[Image.new("RGB", img.size, "blue")],
                 duration=50, loop=0, xmp=b"private_metadata")
    return output.getvalue()


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP", "GIF"])
def test_pixels_publication_is_upright_static_stripped_and_not_claimed_original(gallery, fmt):
    raw = decorated(fmt)
    gallery.web.pages = [replace(ARTICLE, images=PICTURES[:1])]
    gallery.web.files[PICTURES[0]] = raw
    gallery.model.replies = [FETCH, approved(gallery, (0,)), ""]
    rid = run(gallery, MEDIA)
    asset = result(gallery.model.calls[1], "media")["assets"][0]
    assert asset["converted"] and asset["coverage"] == "static_frame"
    packet = deliver(gallery)
    assert packet.kind == "image"
    clean = assets.load_image(gallery.app.store.root, packet.asset)
    assert [n for _, n in ledger(gallery, rid)] == [len(clean)]
    assert clean != raw and b"private_metadata" not in clean
    with Image.open(BytesIO(clean)) as img:
        assert img.format in ("PNG", "JPEG") and not img.getexif() and "xmp" not in img.info
        assert getattr(img, "n_frames", 1) == 1 and img.convert("RGB").getpixel((3, 3))[0] > 220
        assert img.size == ((27, 48) if fmt in ("JPEG", "PNG") else (48, 27))


@pytest.mark.parametrize("alpha, suffix, mime", [(255, ".jpg", "image/jpeg"), (80, ".png", "image/png")])
def test_single_webp_is_delivered_as_wechat_picture(gallery, alpha, suffix, mime):
    from adapters.windows_wechat.v3.desktop import image_extension
    from wechat_agent.v3.contracts import Rejected

    r = gallery
    source = BytesIO()
    Image.new("RGBA", (32, 24), (200, 80, 30, alpha)).save(source, "WEBP", lossless=True)
    url = "https://photos.example/static.webp"
    r.web.pages = [replace(ARTICLE, images=(url,))]
    r.web.files[url] = source.getvalue()
    r.model.replies = [FETCH, approved(r, (0,)), ""]
    rid = run(r, MEDIA)
    asset = result(r.model.calls[1], "media")["assets"][0]
    assert asset["converted"] and asset["mime"] == mime
    packet = deliver(r)
    assert packet.kind == "image" and packet.asset.endswith(suffix)
    raw = assets.load_image(r.app.store.root, packet.asset)
    assert [n for _, n in ledger(r, rid)] == [len(raw)]
    assert image_extension(raw) == suffix[1:]
    with pytest.raises(Rejected):
        image_extension(source.getvalue())
    with Image.open(BytesIO(raw)) as image:
        assert Image.MIME[image.format] == mime
        assert image.convert("RGBA").getpixel((0, 0))[3] == alpha


def test_image_limits_apply_before_metadata_conversion(monkeypatch):
    assert original_image(b"a" * (assets.MAX_IMAGE + 1)) == "media_too_large"
    monkeypatch.setattr(library, "MAX_PIXELS", 100)
    assert isinstance(original_image(decorated("JPEG")), str)


@pytest.mark.parametrize("issue", ["duplicate", "bytes", "count"])
def test_duplicate_and_capacity_are_distinct_and_partial_publication_is_atomic(gallery, monkeypatch, issue):
    raw = picture()
    if issue == "bytes":
        monkeypatch.setattr(library, "MAX_BATCH", len(raw) + 1)
    elif issue == "count":
        gallery.app.set_video(ROOM, enabled=True, max_images=1)
    images = (PICTURES[0], PICTURES[0]) if issue == "duplicate" else PICTURES[:2]
    gallery.web.files = {images[0]: raw, images[1]: raw}
    gallery.web.pages = [replace(ARTICLE, images=images)]
    gallery.model.replies = [FETCH, approved(gallery, (0,)), "只取到一张。"]
    rid = run(gallery, MEDIA)
    codes = [g["safe_code"] for g in result(gallery.model.calls[1], "media")["gaps"]]
    assert codes == [{"duplicate": "already_tried", "bytes": "media_bytes_limit", "count": "media_count_limit"}[issue]]
    assert [n for _, n in ledger(gallery, rid)] == [len(raw)]
    with gallery.app.store.read() as db:
        assert db.execute("SELECT count(*) FROM artifacts WHERE run=?", (rid,)).fetchone()[0] == 1


def test_screenshot_timeout_never_debits_an_image_slot(trial, monkeypatch):
    r = browser_trial(trial, reader(lambda req: pytest.fail("network"), allow_media=True))
    monkeypatch.setattr(browser, "render", lambda *a, **kw: browser.Rendered("read_timeout"))
    r.model.replies = [browse("screenshot"), "页面加载超时。"]
    rid = run(r, "截图 " + HOST)
    assert not ledger(r, rid)
    assert result(r.model.calls[1], "view")["safe_code"] == "read_timeout"


@pytest.mark.parametrize("inspect", [True, False])
def test_second_video_url_after_preview_or_bad_first_source(gallery, movies, inspect):
    next_page = "https://news.example.org/other"
    second = "https://cdn.example.org/other.mp4"
    movie = movies[0].read_bytes()
    gallery.web.files.update({MOVIE: movie if inspect else Unsafe("media_unreadable"), second: movie})
    gallery.web.pages = [replace(ARTICLE, video=MOVIE), replace(ARTICLE, url=next_page, video=second)]
    gallery.model.replies = [
        tools(("first", "web_fetch", {"target": "link1", "focus": "video", "purpose": "inspect" if inspect else "deliver"})),
        tools(("media", "web_fetch", {"target": "link2", "focus": "video", "include_media": True})),
        approved(gallery, (0,)), "",
    ]
    rid = run(gallery, f"看这两处的视频，选一个直接发过来 {LINK} {next_page}")
    assert gallery.web.downloads == [MOVIE, second]
    first = result(gallery.model.calls[1], "first")
    if inspect:
        assert first.get("preview")
    else:
        assert first["gaps"][0]["safe_code"] == "media_unreadable"
    assert result(gallery.model.calls[2], "media")["assets"][0]["kind"] == "video"
    charged = ledger(gallery, rid)
    assert len(charged) == 1 + int(inspect)
    assert all(key.startswith("video:") and n > 0 for key, n in charged)
    assert deliver(gallery).kind == "video"


def test_eight_image_rounds_compact_seen_pixels_and_keep_earliest_asset_selectable(gallery):
    from wechat_agent.v3.policy.budget import COMPACT_AT, COMPACT_TO, Budget

    r = gallery
    r.app.set_video(ROOM, enabled=True, max_images=12)
    for i in range(8):
        photo = f"https://news.example.org/{i}.png"
        r.web.files[photo] = picture((i + 1, 80, 70))
        r.web.pages.append([replace(ARTICLE, url=f"https://news.example.org/{i}", images=(photo,))])
        r.model.replies.append(tools((f"s{i}", "web_search", {"query": f"松鼠 图片 {i}", "include_media": True})))
    r.model.replies.extend([approved(r, (0,), call="s0"), ""])
    rid = run(r, "搜松鼠图片，比较八张后选一张发来")
    assert len(ledger(r, rid)) == 8
    sizes = []
    for i, call in enumerate(r.model.calls[1:9]):
        sizes.append(Budget().size(call["instructions"], call["messages"], call["tools"]))
        latest = result(call, f"s{i}")["asset_ids"][0]
        assert any(m["role"] == "user" and isinstance(m["content"], list)
                   and latest in m["content"][0]["text"] for m in call["messages"])
    assert max(sizes) <= COMPACT_AT and any(b < a and b <= COMPACT_TO for a, b in pairwise(sizes))
    packet = deliver(r)
    assert assets.load_image(r.app.store.root, packet.asset) == r.web.files["https://news.example.org/0.png"]


def test_at_soft_limit_only_attachment_selection_and_final_answer_remain(gallery):
    from .native_support import names

    r = gallery
    r.web.pages = [replace(ARTICLE, images=PICTURES[:1])]
    r.model.replies = [replace(FETCH, input_tokens=79 * 1024, output_tokens=1024), approved(r, (0,)), "只核实到一张。"]
    run(r, MEDIA)
    assert names(r.model.calls[1]) == {"attach"} and "收尾" in r.model.calls[1]["instructions"]
    assert not names(r.model.calls[2]) and "只核实到一张" in deliver(r).text and deliver(r).kind == "image"


def test_backup_video_charges_the_successful_source_and_never_refetches_it(gallery, movies):
    from wechat_agent.v3.contracts import digest

    r = gallery
    other = "https://news.example.org/other"
    backup = "https://stream.example.org/backup.mp4"
    r.web.files.update({MOVIE: Unsafe("media_unreadable"), backup: movies[0].read_bytes()})
    r.web.pages = [
        replace(ARTICLE, video=MOVIE, video_candidates=(MOVIE, backup)),
        replace(ARTICLE, url=other, video=backup),
    ]
    r.model.replies = [
        tools(("media", "web_fetch", {"target": "link1", "focus": "video"})),
        tools(("again", "web_fetch", {"target": "link2", "focus": "video"})),
        approved(r, (0,)), "",
    ]
    rid = run(r, f"从这两处找一个视频发来 {LINK} {other}")
    assert r.web.downloads == [MOVIE, backup]
    assert [key for key, _ in ledger(r, rid)] == ["video:" + digest(backup, False)]
    assert result(r.model.calls[2], "again")["gaps"][0]["safe_code"] == "already_tried"
    assert deliver(r).kind == "video"


def test_tavily_results_never_have_an_egress_or_dns_exemption(gallery):
    urls = ["https://private.example/img", "https://public.example/a?secret=synthetic",
            "https://public.example/poster.png"]
    called = []

    def serve(req):
        called.append(req.url.path)
        assert "authorization" not in req.headers
        return httpx.Response(302, headers={"Location": "http://127.0.0.1/secrets"})

    image_port(gallery, serve, {"images": urls})
    gallery.model.replies = [SEARCH, "没有拿到可用的图片。"]
    rid = run(gallery, "请搜聊天截图")
    reply = result(gallery.model.calls[1], "find")
    assert called == ["/poster.png"] and not ledger(gallery, rid)
    assert len(reply["gaps"]) == 3 and {g["safe_code"] for g in reply["gaps"]} == {"egress_denied"}
    assert not reply["asset_ids"] and "synthetic" not in str(gallery.model.calls)
