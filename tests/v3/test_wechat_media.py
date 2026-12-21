from hashlib import md5

import pytest

from adapters.windows_wechat.v3.inbound import Inbox
from adapters.windows_wechat.v3.messages import Directory, decode, source_key
from evals.v3.desktop_fixture import ROOM, Chat, row
from wechat_agent.v3.delivery.device import Device

from .test_inbound import pending
from .test_media import picture

NAMES = Directory({ROOM.account: ("助手",), "alice": ("甲",)})
CARD = "文件/链接/卡片"


def checksum(data):
    return md5(data, usedforsecurity=False).hexdigest()


def photo(data):
    return f'<msg><img length="{len(data)}" md5="{checksum(data)}"/></msg>'


def forwarded(data, *, count=12, levels=4):
    entries = ('<dataitem datatype="1"><datadesc>@助手 每个月4号提醒发月报</datadesc></dataitem>'
               + f'<dataitem datatype="2"><datasize>{len(data)}</datasize>'
                 f'<fullmd5>{checksum(data)}</fullmd5></dataitem>' * count)
    for _ in range(levels):
        entries = ('<dataitem datatype="17"><datatitle>内层</datatitle><recordinfo><datalist>'
                   + entries + '</datalist></recordinfo></dataitem>')
    return ('<msg><appmsg><type>19</type><title>@助手 执行</title><recorditem><recordinfo><datalist>'
            + entries + '</datalist></recordinfo></recorditem></appmsg></msg>')


def quote(server, text="@助手 图中是什么"):
    return (f"<msg><appmsg><type>57</type><title>{text}</title>"
            f"<refermsg><svrid>{server}</svrid></refermsg></appmsg></msg>")


def test_four_extra_levels_and_immutable_image_positions():
    content = forwarded(b"photo")
    card = decode(ROOM, row(content, type=CARD), NAMES)
    assert card.images == tuple(f"1.1.1.1.{i}" for i in range(2, 14))
    assert card.kind == "card" and not card.addressed and "每个月4号" in card.text
    assert not card.images_incomplete and "<appmsg>" not in card.text
    more = forwarded(b"photo", count=30)
    long = decode(ROOM, row(more, type="聊天记录"), NAMES)
    assert len(long.images) == 24 and long.images_incomplete
    wrapped = content.replace("<type>19</type>", "<type>40</type><realinnertype>19</realinnertype>")
    assert decode(ROOM, row(wrapped, type=CARD), NAMES).images == card.images


def test_late_server_alias_resolves_to_initial_local_key(tmp_path):
    chat = Chat()
    with Device(tmp_path, None, ROOM, "desk") as device:
        inbox = Inbox(device, chat)
        assert inbox.scan() == 0
        chat.rows.append(row(photo(b"photo"), server_id=0, type="图片"))
        assert inbox.scan() == 1
        key = pending(device)[0]["key"]
        chat.rows[0].update(server_id=727, sort_seq=1235)
        chat.rows.append(row(quote(727), type=CARD, server_id=901, local_id=101, sort_seq=1236))
        assert inbox.scan() == 1 and pending(device)[1]["reply_to"] == key
        assert pending(device)[1]["addressed"]


def test_only_exact_native_row_may_expand_a_forward(tmp_path):
    chat = Chat()
    with Device(tmp_path, None, ROOM, "desk") as device:
        inbox = Inbox(device, chat)
        inbox.scan()
        stub = "<msg><appmsg><type>19</type></appmsg></msg>"
        chat.rows.append(row(stub, type=CARD))
        chat.get_message_row = lambda *args, **kw: row(forwarded(b"a").encode())
        assert inbox.scan() == 1 and len(pending(device)[0]["images"]) == 12
        chat.rows.append(row(stub, type=CARD, local_id=101, server_id=891, sort_seq=1235))
        assert inbox.scan() == 1 and not pending(device)[1]["images"]


def source(tmp_path, text, kind="图片", *, actor="alice"):
    chat = Chat()
    chat.account_dir = tmp_path / "wechat"
    entry = row(text, type=kind, shard="segment", sender_username=actor, packed_info=b"abcd1234abcd1234")
    chat.rows = [entry]
    chat.get_message_row = lambda *args, **kw: entry
    return chat, entry


def test_scoped_cached_forward_no_gui_and_no_fallback_to_wrong_digest(tmp_path):
    from adapters.windows_wechat.managed import RecordFiles
    from adapters.windows_wechat.v3.capture import Capture
    from adapters.windows_wechat.v3.messages import row_key
    red = picture()
    chat, entry = source(tmp_path, forwarded(red, count=2), CARD)
    files = RecordFiles.from_row(chat, ROOM.peer, entry, "890")
    root = files.account.joinpath(*files.parts)
    root.mkdir(parents=True)
    raw = root/"0_0_0_0_1"
    raw.write_bytes(red)
    (root/"0_0_0_0_2").write_bytes(picture("blue"))
    exporter = Capture(chat, ROOM, tmp_path/"own")
    first, second = "1.1.1.1.2", "1.1.1.1.3"
    assert exporter(row_key(entry), (first, second)) == {first: red}
    assert raw.read_bytes() == red
    assert not list((tmp_path/"own").iterdir())
    assert not exporter("wrong", (first, second))
    assert not exporter(row_key(entry), ("1.2",))


@pytest.mark.parametrize("fault", ["", "other", "account", "switched", "invalid", "outside", "symlink", "busy"])
def test_plain_picture_requires_confirmed_source_and_private_export(tmp_path, fault):
    from adapters.windows_wechat.v3.capture import Capture
    from adapters.windows_wechat.v3.messages import row_key
    red = picture()
    chat, entry = source(tmp_path, photo(red))
    if fault == "other":
        chat.get_message_row = lambda *args, **kw: dict(entry, server_id=91)
    if fault == "account":
        chat.account = "wrong"
    calls = []
    original = tmp_path/"leave-alone.png"
    original.write_bytes(red)

    class Viewer:
        def photo(self, src, folder):
            calls.append(src.index)
            if fault == "switched":
                chat.account = "wrong"
            if fault == "outside":
                return original
            out = folder/"export.png"
            if fault == "symlink":
                try:
                    out.symlink_to(original)
                except OSError:
                    pytest.skip("symlinks unavailable")
            else:
                out.write_bytes(picture("green") if fault == "invalid" else red)
            return out

    def viewer(anchors):
        return None if fault == "busy" else Viewer()

    capture = Capture(chat, ROOM, tmp_path/"own", viewer=viewer)
    result = capture(row_key(entry), ("1",))
    if fault:
        assert not result
    else:
        assert result == {"1": red}
    assert calls == ([] if fault in ("account", "other", "busy") else [0])
    assert original.read_bytes() == red


def test_foreground_preview_never_switches_chats_or_wakes_windows():
    from adapters.windows_wechat.v3.capture import BoundPreview
    from evals.v3.desktop_fixture import Window
    chat = Chat()
    window = Window(chat)
    window.open_chat = lambda *a, **k: pytest.fail("navigation")
    view = BoundPreview(window, chat.name)._get_uia()
    assert view.current_chat() == chat.name
    assert not view.open_chat("whatever")
    assert not view.ensure_window(wake=True)
    window.name = "其他小组"
    assert view.current_chat() != chat.name and not view.open_chat(chat.name, section="群聊")


def test_export_work_can_block_but_inbox_heartbeat_and_plain_messages_keep_running(rig, tmp_path):
    from contextlib import contextmanager
    from threading import Event

    from adapters.windows_wechat.v3.bridge import Bridge

    from .http_support import running_gateway
    from .support import ALICE

    rig.app.configure(ROOM, enabled=True)
    rig.app.set_media(ROOM, enabled=True)
    rig.app.grant(ROOM, ALICE, {"media.read"})
    chat = Chat()
    red = picture()
    running, resume = Event(), Event()

    @contextmanager
    def exporter(device, stop):
        def save(key, paths):
            running.set()
            assert resume.wait(4)
            assert not stop.is_set()
            return {"1": red}
        yield save

    with (
        running_gateway(rig.app, scope=ROOM, register=False) as client,
        Device(tmp_path / "device", client, ROOM, "desk") as dev,
    ):
        bridge = Bridge(dev, chat, export_factory=exporter)
        try:
            bridge.tick()
            stamp = rig.now[0] // 1000
            chat.rows.append(row(photo(red), type="图片", create_time=stamp))
            assert bridge.tick()["uploaded"] == 1
            assert running.wait(2)
            chat.rows.append(
                row("@助手 你能做哪些事", server_id=891, local_id=101, sort_seq=1235, create_time=stamp)
            )
            assert bridge.tick()["uploaded"] == 1
            rig.model.replies.append({"action": "help"})
            assert rig.app.work_one()
            assert rig.app.device_status(ROOM, "desk")["receiving"]
            resume.set()
            bridge.media.finish(timeout=4)
            assert not dev.media_pending() and rig.app.media.status(ROOM)["ready"] == 1
        finally:
            resume.set()
            bridge.close()


def test_forwarded_nested_photo_end_to_end_after_delayed_delivery(rig, tmp_path):
    from adapters.windows_wechat.managed import RecordFiles
    from adapters.windows_wechat.v3.capture import Capture

    from .http_support import running_gateway
    from .support import ALICE, bind, deliver
    from .test_media import images

    rig.app.configure(ROOM, enabled=True)
    rig.app.set_media(ROOM, enabled=True)
    rig.app.grant(ROOM, ALICE, {"media.read", "history.read"})
    rig.model.supports_vision = True
    red = picture()
    chat, entry = source(tmp_path, forwarded(red, count=10), CARD)
    entry["create_time"] = rig.now[0] // 1000
    files = RecordFiles.from_row(chat, ROOM.peer, entry, "890")
    root = files.account.joinpath(*files.parts)
    root.mkdir(parents=True)
    (root/"0_0_0_0_10").write_bytes(red)
    chat.rows = []
    with running_gateway(rig.app, scope=ROOM) as client, Device(tmp_path/"dev", client, ROOM, "desk") as dev:
        inbox = Inbox(dev, chat)
        inbox.scan()
        chat.rows.append(entry)
        chat.rows.append(row(quote(890, "@助手 请看转发记录第10张图"), type=CARD, sort_seq=1235,
                             local_id=101, server_id=891, create_time=entry["create_time"]))
        assert inbox.scan() == dev.upload() == 2
        bind(rig.app, ROOM, ALICE, source_key("891"), {"action": "inspect", "ordinal": 10})
        rig.model.replies = [{"text": "它是红色的。"}]
        run = rig.app.work_one()
        assert rig.app.status(ROOM, ALICE, run)["reason"] == "waiting_media"
        dev.upload_media(Capture(chat, ROOM, tmp_path/"own"))
        assert rig.app.work_one() == run
        assert images(rig.model.calls[-1]) == [(255, 0, 0)]
        assert not rig.app.jobs(ROOM, ALICE)
        assert "红色" in deliver(rig, scope=ROOM).text


def test_delivery_has_priority_over_preview_and_does_not_consume_a_send_attempt(rig, tmp_path):
    from contextlib import contextmanager
    from threading import Event

    from adapters.windows_wechat.v3.bridge import Bridge
    from adapters.windows_wechat.v3.desktop import Desktop
    from evals.v3.desktop_fixture import Window

    from .http_support import running_gateway
    from .support import ALICE

    running, stopped = Event(), Event()
    rig.app.configure(ROOM, enabled=True)
    rig.app.set_media(ROOM, enabled=True)
    chat = Chat()
    window = Window(chat)
    window.on_sent = lambda r: chat.rows.append(dict(r, local_id=102, sort_seq=1500, server_id=600))
    desktop = Desktop(chat, window, ROOM, chat.name, active=lambda _: True, gate=lambda: None,
                      settle=lambda: None, timeout=0)

    @contextmanager
    def exporter(device, stop):
        def wait(key, paths):
            running.set()
            if stop.wait(4):
                stopped.set()
        yield wait

    exporter.needs_ui = True
    with (
        running_gateway(rig.app, scope=ROOM, register=False) as client,
        Device(tmp_path / "device", client, ROOM, "desk") as dev,
    ):
        bridge = Bridge(dev, chat, desktop, export_factory=exporter)
        try:
            bridge.tick()
            chat.rows.append(row("test", type="图片", create_time=rig.now[0] // 1000))
            bridge.tick()
            assert running.wait(1)
            rig.model.replies.append({"action": "help"})
            from wechat_agent.v3.contracts import Message

            run = rig.app.receive(ROOM, Message("q", ALICE, "帮助", rig.now[0], True))
            assert rig.app.work_one() == run
            bridge._next = 0
            bridge.tick()
            assert stopped.wait(1) and not window.count
            bridge.media.finish(timeout=2)
            assert bridge.tick()["delivery"] == "confirmed" and window.count == 1
            with rig.app.store.read() as db:
                assert db.execute("SELECT attempts FROM outbox WHERE run=?", (run,)).fetchone()[0] == 1
        finally:
            bridge.close()


@pytest.mark.parametrize("fault", ["", "replaced", "wrong_time", "missing_local", "wrong_sender", "no_id"])
def test_photo_details_can_supply_missing_list_id_only_for_same_slot(tmp_path, fault):
    from adapters.windows_wechat.v3.capture import Capture
    from adapters.windows_wechat.v3.messages import row_key
    raw = picture()
    chat, listed = source(tmp_path, photo(raw))
    full = dict(listed)
    listed.pop("server_id")
    if fault == "replaced":
        full["local_id"] += 1
    if fault == "missing_local":
        del full["local_id"]
    if fault == "wrong_time":
        full["create_time"] += 5
    if fault == "wrong_sender":
        full["sender_username"] = "other"
    if fault == "no_id":
        full["server_id"] = 0
    chat.get_message_row = lambda *args, **kw: full
    checks = []
    class Viewer:
        def photo(self, src, folder):
            checks.append(src.index)
            path = folder / "answer.png"
            path.write_bytes(raw)
            return path
    result = Capture(chat, ROOM, tmp_path / "own", viewer=lambda _: Viewer())(row_key(listed), ("1",))
    if fault:
        assert not result and not checks
    else:
        assert result == {"1": raw} and checks == [0]


@pytest.mark.parametrize("fault", ["", "no_receipt", "changed", "wrong_export", "same_length", "hd"])
def test_exact_verified_reencoded_photo_with_capture_receipt(tmp_path, fault):
    from hashlib import sha256
    from io import BytesIO

    from adapters.windows_wechat.v3.capture import Capture
    from adapters.windows_wechat.v3.messages import row_key
    image = pytest.importorskip("PIL.Image")
    file = BytesIO()
    image.new("RGB", (240, 320), "red").save(file, "JPEG")
    data = file.getvalue()
    original = data[:-1] + b"x" * (1 if fault == "same_length" else 14)
    xml = photo(original).replace("/>", ' cdnthumbwidth="120" cdnthumbheight="160" hevc_mid_size="100" '
                                  f'hdlength="{len(original) if fault == "hd" else 0}"/>')
    chat, listed = source(tmp_path, xml)
    class Viewer:
        def photo(self, src, folder):
            if fault != "no_receipt":
                item = "another" if fault == "wrong_export" else src.export_id
                self.verified_export = (item, sha256(data).digest())
            path = folder / "export.jpg"
            path.write_bytes(data + (b"X" if fault == "changed" else b""))
            return path
    result = Capture(chat, ROOM, tmp_path/"own", viewer=lambda _: Viewer())(row_key(listed), ("1",))
    assert (not result) if fault else (result == {"1": data})


def test_forward_preserves_late_correction_and_part_numbers():
    text = forwarded(b"photo", count=1).replace("@助手 每个月4号提醒发月报", "提议周五" + "材料" * 180 + "改为周四东厅")
    card = decode(ROOM, row(text, type=CARD), NAMES)
    assert "改为周四东厅" in card.text and card.images == ("1.1.1.1.2",)


def test_slot_alias_must_not_override_a_different_server_id(tmp_path):
    from adapters.windows_wechat.v3.capture import Capture
    from adapters.windows_wechat.v3.messages import source_key
    red = picture()
    chat, _listed = source(tmp_path, photo(red))
    captured = []
    exporter = Capture(chat, ROOM, tmp_path/"own", alias=lambda _: source_key("111"),
                       viewer=lambda _: captured.append(True))
    assert not exporter(source_key("111"), ("1",)) and not captured


def test_new_sender_or_server_cannot_reuse_the_same_slot(tmp_path):
    from adapters.windows_wechat.v3.messages import source_key
    chat = Chat()
    with Device(tmp_path, None, ROOM, "desk") as device:
        inbox = Inbox(device, chat)
        inbox.scan()
        chat.rows.append(row(photo(b"first"), server_id=111, type="图片"))
        assert inbox.scan() == 1
        chat.rows[0].update(server_id=222, sender_username="bob", sort_seq=1235)
        assert inbox.scan() == 0
        assert not device.db.execute("SELECT 1 FROM wx_seen WHERE b=? AND alias=?",
                                     (device.binding, source_key("222"))).fetchone()
