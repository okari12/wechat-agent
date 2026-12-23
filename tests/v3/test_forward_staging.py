"""A local gateway, device journal and simulated WeChat 4.x DB. No native client."""

import json
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace
from xml.sax.saxutils import escape

import pytest

from adapters.windows_wechat.v3 import forward_ui, staging
from adapters.windows_wechat.v3.__main__ import main
from adapters.windows_wechat.v3.desktop import Desktop
from adapters.windows_wechat.v3.messages import source_key
from evals.v3.desktop_fixture import Window, row
from wechat_agent.v3.__main__ import verified_devices
from wechat_agent.v3.contracts import Rejected, native_media
from wechat_agent.v3.delivery.device import Confirmation, Device, Payload

from .http_support import handshake, running_gateway
from .native_support import ARTICLE, LINK, result, run, tools
from .support import ALICE, ROOM
from .test_media import picture
from .test_read_assets import MOVIE, PICTURES
from .test_read_assets import gallery as gallery  # noqa: PLC0414
from .test_share_media import CLIP, forward, pick
from .test_share_media import PICTURES as PICTURES_AUTO
from .test_share_media import clips as clips  # noqa: PLC0414
from .test_share_media import movies as movies  # noqa: PLC0414
from .test_share_media import visual as visual  # noqa: PLC0414
from .test_share_media import web as web  # noqa: PLC0414
from .test_shares import OK
from .test_shares import card as incoming_card

FORMATS = ("original_image", "forward_bundle", "native_media", "video")
READY_VIDEO = '<msg><videomsg cdnvideourl="opaque" length="90" offset="90"/></msg>'


def grant(r):
    r.app.verified_original_devices = {(ROOM.key, "desk", f) for f in FORMATS[:2]}


class DB:
    account = ROOM.account
    name = "演练群"

    def __init__(self):
        self.history = {"filehelper": [], ROOM.peer: []}
        self.native = {}
        self.groups = [{"name": self.name, "username": ROOM.peer}]

    def get_self_info(self):
        return {"username": self.account}

    def get_groups(self):
        return self.groups

    def get_messages(self, peer, limit):
        return self.history[peer][::-1][:limit]

    def get_message_row(self, peer, lid, shard=None):
        return self.native[peer, lid]

    def write(self, peer, kind, body="", who=ROOM.account):
        i = len(self.native) + 1
        summary = row("", type=kind, local_id=i, sort_seq=i, shard=1, sender_username=who, server_id=None)
        self.history[peer].append(summary)
        self.native[peer, i] = dict(
            summary,
            server_id=str(i + 100),
            talker=peer,
            content=pytest.importorskip("zstandard")
            .ZstdCompressor()
            .compress(body.encode()),
        )
        return self.native[peer, i]


class Client(Window):
    pid = 313

    def __init__(self):
        super().__init__(DB())
        self.on_sent = lambda r: self.chat.write(self.peer, r["type"], r["content"])
        self.opened = []
        self.sent_files = []
        self.merged = 0

    @property
    def peer(self):
        return "filehelper" if self.name == staging.HELPER else ROOM.peer

    def open_chat(self, title, *, section=None, retries=1):
        assert not self.edit and retries == 1
        self.opened.append((title, section))
        self.name = title
        return True

    def send_file(self, path, who, verify):
        from pathlib import Path

        assert self.peer == "filehelper" and who is None and not verify
        self.sent_files.append(Path(path))
        assert self.sent_files[-1].read_bytes()[4:8] == b"ftyp"
        self.chat.write(self.peer, "视频", READY_VIDEO)
        return {"status": "ok"}

    def merge(self, transfer):
        before = transfer.before_forward()
        assert transfer.ids == [str(100 + r["local_id"]) for r in self.chat.history["filehelper"][-len(transfer.ids) :]]
        self.merged += 1
        self.chat.write(ROOM.peer, "文件/链接/卡片", card(transfer.payload))
        return before


def card(p, *, tag="19", number=None, order=None, text=None):
    types = {"text": 1, "image": 2, "video": 4}
    caption = escape(p.text if text is None else text)
    items = "".join(
        f'<dataitem datatype="{types[k]}"><datadesc>{caption if k == "text" else ""}</datadesc></dataitem>'
        for k in order or p.order
    )
    inner = f'<recordinfo><datalist count="{len(p.order) if number is None else number}">{items}</datalist></recordinfo>'
    return f"{ROOM.account}:\n<msg><appmsg><type>{tag}</type><recorditem><![CDATA[{inner}]]></recorditem></appmsg></msg>"


@pytest.fixture
def desk(monkeypatch):
    ui = Client()
    d = Desktop(
        ui.chat,
        ui,
        ROOM,
        ui.chat.name,
        active=lambda hwnd: hwnd == 17 and ui.active,
        gate=lambda: None,
        settle=lambda: None,
        timeout=0,
        controls=object(),
    )
    d.original_enabled = d.video_enabled = True
    d.staging_chat = staging.HELPER
    monkeypatch.setattr(forward_ui, "merge", ui.merge)
    return d


def test_automatic_card_max_album_and_clip_one_target_and_cache_recheck(clips, tmp_path, desk):
    r = clips
    grant(r)
    r.app.set_web(ROOM, enabled=True, auto=True)
    r.app.set_video(ROOM, enabled=True, max_images=12)
    links = tuple(f"https://cdn.example/{i}.png" for i in range(12))
    r.reader.response = replace(r.reader.response, images=links)
    r.files.update({link: picture((i, 40, 61)) for i, link in enumerate(links)})
    with (running_gateway(r.app) as http, Device(tmp_path / "d", http, ROOM, "desk") as device):
        for n in (1, 2):
            r.model.replies.extend([pick(r), OK["text"]])
            rid = incoming_card(r, f"new-{n}")
            assert rid and r.app.work_one() == rid
            assert device.poll(desk.ready, desk.submit, formats=FORMATS) == "confirmed"
            assert desk.gui.merged == n and len(desk.chat.history[ROOM.peer]) == n
            assert len(desk.chat.history["filehelper"]) == 14 * n
            assert len(r.transfers) == 13
            assert device.poll(desk.ready, desk.submit, formats=FORMATS) is None


def test_automatic_share_caption_and_one_video(clips):
    grant(clips)
    clips.app.set_web(ROOM, enabled=True, auto=True)
    clips.reader.response = replace(clips.reader.response, images=())
    rid = incoming_card(clips, "video")
    assert rid and clips.app.work_one() == rid and not clips.model.calls
    with clips.app.store.read() as db:
        assert [r[0] for r in db.execute("SELECT kind FROM outbox WHERE run=? ORDER BY part", (rid,))] == ["forward_bundle"]
        route = db.execute("SELECT detail FROM trace WHERE run=? AND code='layout' ORDER BY seq", (rid,)).fetchone()
        assert json.loads(route[0]) == {"part": 0, "requested_layout": "auto", "fallback_reason": "",
                                        "actual_layout": "bundle"}


def test_requested_share_reviewed_originals_and_video_one_target_receipt(clips, tmp_path, desk):
    r = clips
    grant(r)
    rid = forward(r, layout="bundle")
    with r.app.store.read() as db:
        rows = db.execute("SELECT * FROM outbox WHERE run=?", (rid,)).fetchall()
        assert len(rows) == 1 and rows[0]["kind"] == "forward_bundle"
        assert json.loads(rows[0]["actual"])["caption"] and "新版" in rows[0]["text"]
    ui = desk.gui
    ui.chat.write("filehelper", "文本", "不属于本轮")
    ui.chat.write(ROOM.peer, "文件/链接/卡片", "<appmsg><type>19</type></appmsg>")
    with (running_gateway(r.app) as http, Device(tmp_path / "d", http, ROOM, "desk") as d):
        assert d.poll(desk.ready, desk.submit, formats=FORMATS) == "confirmed"
        assert ui.merged == 1 and ui.count == 3 and ui.peer == ROOM.peer
        assert ui.png == r.files[PICTURES_AUTO[1]]
        assert len(ui.sent_files) == 1 and not ui.sent_files[0].exists()
        assert d.resolve(source_key("107")) == rows[0]["id"]
        assert not d.resolve(source_key("106"))
        assert d.poll(desk.ready, desk.submit, formats=FORMATS) is None
        assert not d.db.execute("SELECT * FROM original_receipts").fetchone()
    with r.app.store.read() as db:
        item = db.execute("SELECT receipt FROM outbox WHERE run=?", (rid,)).fetchone()
        emitted = json.loads(item[0])
        assert emitted["native"] == native_media(["text", "image", "image", "video"])
        assert "digests" not in emitted


@pytest.mark.parametrize("clip_first", [True, False])
def test_model_can_select_mixed_handles_in_either_order(gallery, movies, clip_first):
    r = gallery
    grant(r)
    r.app.set_video(ROOM, enabled=True, max_images=1)
    r.web.files[MOVIE] = movies[0].read_bytes()
    r.web.pages = [replace(ARTICLE, images=PICTURES[:1], video=MOVIE)] * 2
    ids = []
    modes = ["video", "images"] if clip_first else ["images", "video"]

    def fetch(mode):
        return tools((mode, "web_fetch", {"target": "link1", "focus": mode}))

    def select():
        ids.extend(result(r.model.calls[-1], m)["asset_ids"][0] for m in modes)
        return tools(("select", "attach", {"asset_ids": ids, "layout": "bundle"}))

    r.model.replies = [fetch(modes[0]), fetch(modes[1]), select, "周五可见。"]
    run(r, "把正文、图片和视频合并转发到群里 " + LINK)
    p = r.app.delivery.claim(ROOM, "desk")
    assert (p.kind == "forward_bundle" and len(p.parts) == 3 and p.text.startswith("周五可见。")), (p, r.web.downloads)
    assert p.parts[0] == ("", sha256(p.text.encode()).hexdigest())
    assert p.parts[1][0].endswith(".mp4") == clip_first


def test_video_over_limit_keeps_caption_and_reviewed_photos(visual):
    r = visual
    grant(r)
    r.reader.response = replace(r.reader.response, video=CLIP, video_bytes=2**31)
    forward(r, layout="bundle", answer="新版减少了等待。视频超过上限，只附上图片。")
    assert result(r.model.calls[-2], "read")["gaps"][-1]["safe_code"] == "media_too_large"
    p = r.app.delivery.claim(ROOM, "desk")
    assert p.kind == "forward_bundle" and "上限" in p.text and "新版" in p.text
    assert len(p.parts) == 3 and not p.asset
    assert CLIP not in [url for url, _ in r.transfers]


@pytest.mark.parametrize(
    "failure",
    ["count", "missing", "order", "crash", "extra", "draft", "title", "revoke", "stale", "replaced", "timeout"],
)
def test_no_success_from_staging_no_retry(desk, visual, tmp_path, monkeypatch, failure):
    r = visual
    grant(r)
    forward(r, layout="bundle")
    ui = desk.gui

    def bad_transfer(t):
        if failure == "extra":
            ui.chat.write("filehelper", "文本", "他人插话")
        elif failure == "title":
            ui.chat.groups.append(dict(ui.chat.groups[0], username="other"))
        elif failure == "revoke":
            r.app.grant(ROOM, ALICE, set())
        elif failure == "stale":
            r.now[0] += 31_000
        elif failure == "replaced":
            ui.chat.native["filehelper", 1]["server_id"] = "999"
        elif failure == "crash":
            raise OSError
        elif failure == "draft":
            ui.edit = "人工草稿"
            raise OSError
        before = t.before_forward()
        if failure == "count":
            ui.chat.write(ROOM.peer, "聊天记录", card(t.payload, number=2))
        elif failure == "order":
            ui.chat.write(ROOM.peer, "聊天记录", card(t.payload, order=("image", "image", "text")))
        elif failure != "missing":
            raise AssertionError("no permit to send")
        return before

    monkeypatch.setattr(forward_ui, "merge", bad_transfer)
    if failure == "timeout":
        monkeypatch.setattr(staging.Transfer, "tail", lambda *a, **kw: (_ for _ in ()).throw(TimeoutError()))
    with (running_gateway(r.app) as http, Device(tmp_path / "d", http, ROOM, "desk") as d):
        assert d.poll(desk.ready, desk.submit, formats=FORMATS) == "uncertain"
        if failure == "stale":
            handshake(http)
        assert d.poll(desk.ready, desk.submit, formats=FORMATS) is None
        assert not d.db.execute("SELECT * FROM reply_links").fetchone()
        assert ui.count == (0 if failure == "timeout" else 3)
        assert len(ui.chat.history[ROOM.peer]) == int(failure in ("count", "order"))
    if failure == "draft":
        assert ui.edit == "人工草稿" and ui.peer == "filehelper"


def test_single_original_is_never_staged(gallery, desk, tmp_path):
    from .test_read_assets import FETCH, MEDIA, approved

    r = gallery
    grant(r)
    r.web.pages = [replace(ARTICLE, images=PICTURES[:1])]
    r.model.replies = [FETCH, approved(r, (0,)), ""]
    run(r, MEDIA)
    with (running_gateway(r.app) as http, Device(tmp_path / "d", http, ROOM, "desk") as d):
        assert d.poll(desk.ready, desk.submit, formats=FORMATS) == "confirmed"
        assert not desk.gui.opened and desk.gui.png == r.web.files[PICTURES[0]]
        assert d.db.execute("SELECT count(*) FROM native_receipts").fetchone()[0] == 1


def test_native_card_proof_does_not_accept_fake_digests_from_adapter(visual, tmp_path):
    grant(visual)
    forward(visual, layout="bundle")
    with (running_gateway(visual.app) as http, Device(tmp_path / "d", http, ROOM, "desk") as d):
        assert (d.poll(lambda: True, lambda p: Confirmation("fake", p.checksums()), formats=FORMATS) == "uncertain")


def test_explicit_authorization_and_no_business_group_as_staging():
    args = SimpleNamespace(
        account="tester",
        device="desk",
        verified_device=["desk:123@chatroom"],
        kind="group",
        peer=None,
    )
    assert {c[2] for c in verified_devices(args)} == {"forward_bundle", "original_image"}
    for entry in ("desk", "desk:*", "other:123@chatroom"):
        args.verified_device = [entry]
        with pytest.raises(ValueError):
            verified_devices(args)
    for flag in (["--mode", "duplex", "--staging-chat", "业务群"], ["--mode", "receive", "--staging-chat", "filehelper"]):
        with pytest.raises(SystemExit):
            main(["--account", "test", "--group-directory", *flag])


@pytest.mark.parametrize(
    "kinds",
    [
        [],
        ["text"],
        ["video"],
        ["video"] * 13,
        ["image", "text"],
        ["image"] * 13,
        ["file", "image"],
        ["image", "text", "text"],
    ],
)
def test_reject_invalid_combinations(kinds):
    with pytest.raises(Rejected):
        native_media(kinds)


def test_require_completed_video_and_verified_inner_record():
    p = Payload(ROOM, "i", "正文\n第二行", b"", order=("text", "video"))
    for tag in ("19", "40</type><realinnertype>19</realinnertype><type>40"):
        assert staging.card_matches(row(card(p, tag=tag), type="聊天记录"), p, ["1", "2"])
    for raw in (
        card(p, tag="57"),
        card(p, text="有出入"),
        card(p, number=1),
        card(p, order=("text", "image")),
        card(p).replace("<recordinfo>", "<!DOCTYPE a><recordinfo>"),
    ):
        assert not staging.card_matches(row(raw, type="聊天记录"), p, ["1", "2"])
    assert staging.uploaded(READY_VIDEO)
    assert not staging.uploaded(READY_VIDEO.replace('90"/>', '89"/>'))
    assert not staging.uploaded(READY_VIDEO.replace("opaque", ""))
    assert not staging.uploaded(READY_VIDEO.replace('length="90" offset="90"', 'length="0"'))


def test_guard_revoked_before_second_staging_operation(desk):
    ui = desk.gui
    p = Payload(
        ROOM,
        "bound",
        "第一条",
        b"",
        originals=(picture("red"),),
        order=("text", "image"),
        staging_guard=lambda: not ui.count,
    )
    assert desk.submit(p) is None
    assert ui.count == 1 and not ui.merged and not ui.chat.history[ROOM.peer]
    assert desk.receipt_code == "staging_revoked"


def test_hidden_frames_never_travel_as_original_images():
    from io import BytesIO

    from PIL import Image

    from wechat_agent.v3.web.media import original_image

    data = BytesIO()
    with (Image.new("RGB", (48, 48), "red") as a, Image.new("RGB", (48, 48), "blue") as b):
        a.save(data, "PNG", save_all=True, append_images=[b])
    cleaned, mime, preview = original_image(data.getvalue())
    assert mime == "image/png" and cleaned != data.getvalue()
    for encoded in (cleaned, preview):
        with Image.open(BytesIO(encoded)) as frame:
            assert frame.n_frames == 1 and frame.convert("RGB").getpixel((0, 0)) == (255, 0, 0)


@pytest.mark.parametrize("interrupt", ["ticket", "ack"])
def test_restart_reconciles_only_durable_evidence(visual, tmp_path, desk, interrupt, monkeypatch):
    r = visual
    grant(r)
    forward(r, layout="bundle")
    folder = tmp_path / "d"
    with running_gateway(r.app) as http:
        with Device(folder, http, ROOM, "desk") as d:
            if interrupt == "ticket":

                def crash(*_):
                    raise KeyboardInterrupt

                monkeypatch.setattr(forward_ui, "merge", crash)
            else:
                post = d.post

                def interrupted(path, body):
                    if path == "outbox/receipt":
                        raise KeyboardInterrupt
                    return post(path, body)

                d.post = interrupted
            with pytest.raises(KeyboardInterrupt):
                d.poll(desk.ready, desk.submit, formats=FORMATS)
            assert (d.db.execute("SELECT acknowledged FROM submissions").fetchone()[0] == 0)
            assert desk.gui.count == 3
        with Device(folder, http, ROOM, "desk") as d:
            assert d.poll(desk.ready, desk.submit, formats=FORMATS) is None
            assert desk.gui.count == 3 and desk.gui.merged == int(interrupt == "ack")
            with r.app.store.read() as db:
                state, raw = db.execute("SELECT state,receipt FROM outbox").fetchone()
                assert state == ("confirmed" if interrupt == "ack" else "uncertain")
                assert ("native" in json.loads(raw)) == (interrupt == "ack")


def test_device_cannot_claim_confirmed_if_target_shape_changes(visual, tmp_path, desk):
    r = visual
    grant(r)
    forward(r, layout="bundle")
    sent = []
    with (running_gateway(r.app) as http, Device(tmp_path / "d", http, ROOM, "desk") as d):

        def submit(p):
            sent.append(p)
            return Confirmation("wxfixture", native=native_media(["image", "image"]))

        assert d.poll(desk.ready, submit, formats=FORMATS) == "uncertain"
        assert len(sent) == 1 and not d.resolve("wxfixture")


@pytest.mark.parametrize("tamper", ["caption", "video", "wrong_order", "foreign", "text_digest", "no_device"])
def test_mixed_manifest_tampering_rejected_before_desktop(clips, tmp_path, tamper):
    grant(clips)
    forward(clips, layout="bundle")
    calls = []
    with (running_gateway(clips.app) as http, Device(tmp_path / "d", http, ROOM, "desk") as d):
        post = d.post

        def change(endpoint, data):
            body = post(endpoint, data)
            if endpoint == "outbox/claim":
                p = body["packet"]
                parts = p["originals"]
                if tamper == "caption":
                    p["text"] = "正文被替换"
                elif tamper == "video":
                    parts[-1]["sha256"] = "0" * 64
                elif tamper == "wrong_order":
                    parts[1], parts[2] = parts[2], parts[1]
                elif tamper == "foreign":
                    p["item"] = "another"
                elif tamper == "text_digest":
                    p["text"] = "另一段"
                    parts[0]["sha256"] = sha256(p["text"].encode()).hexdigest()
                else:
                    clips.app.verified_original_devices = set()
            return body

        d.post = change
        d.poll(lambda: True, calls.append, formats=FORMATS)
        assert not calls
    with clips.app.store.read() as db:
        assert not db.execute("SELECT * FROM attempts WHERE begun IS NOT NULL").fetchall()


def test_no_approved_staging_or_video_degrades_before_begin(clips, tmp_path):
    grant(clips)
    forward(clips, layout="bundle")
    seen = []
    with (running_gateway(clips.app) as http, Device(tmp_path / "d", http, ROOM, "desk") as d):
        assert (d.poll(lambda: True, lambda p: seen.append(p) or True, formats=FORMATS[:-1]) == "confirmed")
        assert (len(seen) == 1 and "新版" in seen[0].text and "未能合并转发" in seen[0].text)
        assert not seen[0].order and not seen[0].originals
        with clips.app.store.read() as db:
            out = db.execute("SELECT * FROM outbox").fetchone()
            assert (out["kind"] == "text" and "format_unsupported" in out["fallback_reason"])


def test_periodic_fence_extends_only_active_live_transfer(visual, tmp_path):
    grant(visual)
    forward(visual, layout="bundle")
    active = []

    def submit(p):
        active.append(p.staging_guard)
        for _ in range(8):
            visual.now[0] += 21_000
            assert p.staging_guard()
        visual.now[0] += 12_001
        active.append(p.staging_guard())

    with (running_gateway(visual.app) as http, Device(tmp_path / "d", http, ROOM, "desk") as d):
        assert d.poll(lambda: True, submit, formats=FORMATS) == "uncertain"
        assert len(active) == 2 and active[1] is False
        assert not active[0]()


def test_periodic_fence_keeps_group_directory_fresh(visual, tmp_path):
    from wechat_agent.v3.delivery import directory

    with visual.app.store.write() as db:
        db.execute("INSERT INTO directory_host(id,account,device,instance,seen,checksum) VALUES(1,?,?,?,?,?)",
                   (ROOM.account, "desk", "a" * 32, visual.now[0], "chk"))
        db.execute("INSERT INTO directory_rooms(s,binding,name,present,generation) VALUES(?,?,?,1,?)",
                   (ROOM.key, "bind-room", "测试群", "gen-1"))
    grant(visual)
    forward(visual, layout="bundle")
    with visual.app.store.write() as db:
        db.execute(
            "INSERT OR REPLACE INTO adapter_sessions(s,device,instance,lease,seen,read,desktop,pending,blocked,receipts,rejected) "
            "VALUES(?,?,?,?,?,'ok','ready',0,0,0,0)",
            (ROOM.key, "desk", "a" * 32, "lease-1", visual.now[0]),
        )
    packet = visual.app.delivery.claim(ROOM, "desk", lease="lease-1")
    kinds = ["text" if not name else ("video" if name.endswith(".mp4") else "image") for name, _ in packet.parts]
    assert visual.app.delivery.begin(
        ROOM,
        "desk",
        packet.attempt,
        lease="lease-1",
        originals={
            "item": packet.item,
            "kind": "forward_bundle",
            "digests": [sha for _, sha in packet.parts],
            "native": native_media(kinds),
        },
        verified=visual.app.verified_original_devices,
    )
    for _ in range(3):
        visual.now[0] += 15_000
        with visual.app.store.read() as db:
            directory.resolve(db, ROOM.account, "desk", "bind-room", "gen-1", visual.now[0])
        assert visual.app.delivery.staging(
            ROOM, "desk", packet.attempt, "lease-1", visual.app.verified_original_devices
        ) is True
    with visual.app.store.read() as db:
        directory.resolve(db, ROOM.account, "desk", "bind-room", "gen-1", visual.now[0])


@pytest.mark.parametrize("fail", ["helper_group", "other_approved_group", "unverified", "gate", "previous_send"])
def test_unapproved_helper_or_device_must_not_switch(desk, fail):
    events = []
    if fail == "helper_group":
        desk.chat.groups.append({"name": staging.HELPER, "username": "bad@chatroom"})
    if fail == "other_approved_group":
        desk.staging_chat = "业务群"
    if fail == "unverified":
        desk.original_enabled = False
    if fail == "previous_send":
        desk.gui.edit = "人工草稿"
    p = Payload(
        ROOM,
        "fixed",
        "合法正文",
        b"",
        originals=(picture("red"),),
        order=("text", "image"),
        staging_guard=lambda: events.append(1) or fail != "gate",
    )
    assert desk.submit(p) is None
    assert not desk.gui.opened and not desk.gui.count


def test_forward_ui_matches_wechat_4x_refer_bubble_with_duration():
    from types import SimpleNamespace

    from adapters.windows_wechat.v3 import forward_ui

    assert forward_ui._matches(SimpleNamespace(ClassName="mmui::ChatBubbleReferItemView", Name="视频 0:28"), "video", "")
    assert forward_ui._matches(SimpleNamespace(ClassName="mmui::ChatBubbleReferItemView", Name="图片"), "image", "")
    assert not forward_ui._matches(
        SimpleNamespace(ClassName="mmui::ChatBubbleReferItemView", Name="文件 1.pdf"),
        "video",
        "",
    )


def test_staging_keepalive_renews_during_slow_send_and_skips_image_double_gate(desk):
    import time

    pings, gates = [], []
    desk.gate = lambda: gates.append(1)
    p = Payload(
        ROOM,
        "keepalive",
        "第一条",
        b"",
        originals=(picture("red"), picture("blue")),
        order=("text", "image", "image"),
        staging_guard=lambda: pings.append(time.monotonic()) or True,
    )
    transfer = staging.Transfer(desk, p)
    with transfer.keepalive(interval=0.03):
        time.sleep(0.11)
    assert len(pings) >= 2
    assert desk.submit(p) is not None
    assert len(gates) == 1  # Only raw UIA text is gated; send_image uses wechatauto's own gate.


def test_pre_send_staging_selection_falls_back_to_direct_parts(visual, tmp_path, desk, monkeypatch):
    r = visual
    grant(r)
    forward(r, layout="bundle")
    monkeypatch.setattr(forward_ui, "merge", lambda t: (_ for _ in ()).throw(Rejected("staging_selection")))
    with (running_gateway(r.app) as http, Device(tmp_path / "d", http, ROOM, "desk") as d):
        assert d.poll(desk.ready, desk.submit, formats=FORMATS) == "cancelled"
        assert d.poll(desk.ready, desk.submit, formats=FORMATS) == "confirmed"
        assert d.poll(desk.ready, desk.submit, formats=FORMATS) == "confirmed"
        assert d.poll(desk.ready, desk.submit, formats=FORMATS) == "confirmed"
        assert d.poll(desk.ready, desk.submit, formats=FORMATS) is None
    with r.app.store.read() as db:
        rows = db.execute("SELECT kind,state FROM outbox ORDER BY part").fetchall()
        assert [(row["kind"], row["state"]) for row in rows] == [
            ("forward_bundle", "cancelled"),
            ("text", "confirmed"),
            ("image", "confirmed"),
            ("image", "confirmed"),
        ]


def test_forward_ui_in_staging_accepts_hidden_input_in_multiselect():
    from types import SimpleNamespace

    toolbar = SimpleNamespace(ProcessId=42, IsOffscreen=False, IsEnabled=True,
                              BoundingRectangle=SimpleNamespace(left=0, top=0, right=100, bottom=50))
    transfer = SimpleNamespace(
        gui=SimpleNamespace(pid=42),
        ui=SimpleNamespace(current_chat=lambda: None),
        _target=lambda name: "ready" if name == "文件传输助手" else "wrong_target",
    )
    assert forward_ui._in_staging(transfer, toolbar) is True
    assert forward_ui._in_staging(transfer, None) is False
    transfer.ui = SimpleNamespace(current_chat=lambda: "其他群")
    assert forward_ui._in_staging(transfer, toolbar) is False
    transfer.ui = SimpleNamespace(current_chat=lambda: "文件传输助手")
    assert forward_ui._in_staging(transfer, None) is True


def test_forward_ui_matches_wechat4_multiselect_sender_prefixed_labels():
    from types import SimpleNamespace

    video_node = SimpleNamespace(ClassName="mmui::ChatBubbleReferItemView", Name="原神甘雨 视频 0:36")
    image_node = SimpleNamespace(ClassName="mmui::ChatBubbleReferItemView", Name="原神甘雨 图片")
    text_node = SimpleNamespace(ClassName="mmui::ChatTextItemView", Name="原神甘雨 【我完蛋了】\n打开终端敲汉字了")
    wrong_node = SimpleNamespace(ClassName="mmui::ChatTextItemView", Name="原神甘雨 我在看视频真好看")
    assert forward_ui._matches(video_node, "video", "") is True
    assert forward_ui._matches(image_node, "image", "") is True
    assert forward_ui._matches(text_node, "text", "【我完蛋了】\n打开终端敲汉字了") is True
    assert forward_ui._matches(wrong_node, "video", "") is False


def test_multi_live_photo_bundle_preserves_order_and_delivers_multiple_videos(clips, tmp_path, desk, movies):
    r = clips
    grant(r)
    r.app.set_web(ROOM, enabled=True, auto=True)
    r.app.set_video(ROOM, enabled=True, max_images=6)
    v1, v2 = "https://cdn.example/live1.mp4", "https://cdn.example/live2.mp4"
    img2 = "https://cdn.example/photo2.png"
    r.files[v1] = movies[0].read_bytes()
    r.files[v2] = movies[1].read_bytes()
    r.files[img2] = picture("blue")
    r.reader.response = replace(
        r.reader.response,
        video="",
        video_candidates=(),
        images=("https://cdn.example/cover1.png", img2, "https://cdn.example/cover3.png"),
        videos=((1, (v1,)), (3, (v2,))),
    )
    rid = incoming_card(r, "live-multi")
    assert rid and r.app.work_one() == rid and not r.model.calls
    with (running_gateway(r.app) as http, Device(tmp_path / "d", http, ROOM, "desk") as device):
        assert device.poll(desk.ready, desk.submit, formats=FORMATS) == "confirmed"
    with r.app.store.read() as db:
        row = db.execute("SELECT kind, state, receipt FROM outbox WHERE run=?", (rid,)).fetchone()
        assert row["kind"] == "forward_bundle" and row["state"] == "confirmed"
        assert json.loads(row["receipt"])["native"] == {"method": "native_card", "parts": ["text", "video", "image", "video"]}
