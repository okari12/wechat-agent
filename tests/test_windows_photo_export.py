"""Windows ordinary image exports are identified by the WeChat message, not save time."""
import hashlib
import io
import json
import threading
import time
from types import SimpleNamespace

import pytest


from adapters.windows_wechat.managed import PhotoSource, PictureSave, RecordViewer, record_check


def jpeg(size=(240, 320)):
    Image = pytest.importorskip("PIL.Image")
    out = io.BytesIO()
    Image.new("RGB", size, "gray").save(out, "JPEG")
    return out.getvalue()


def example(tmp_path, *, original=False, hd=False, delta=13, thumb=(120, 160)):
    data = b"original image" if original else jpeg()
    stamp = int(time.time()) - 80
    key = time.strftime("%Y%m%d%H%M%S", time.localtime(stamp))
    row = dict(type="图片", local_id=2468, shard="main", sort_seq=500, create_time=stamp)
    content = data if original else data + b"x" * delta
    digest = hashlib.md5(content, usedforsecurity=False).hexdigest()
    xml = (f'<msg><img md5="{digest}" length="{len(content)}" '
           f'cdnthumbwidth="{thumb[0]}" cdnthumbheight="{thumb[1]}" '
           f'hdlength="{len(content) if hd else 0}" hevc_mid_size="100"/></msg>')
    db = SimpleNamespace(get_message_row=lambda *a, **k: dict(row, content=xml, server_id=81),
                         get_messages=lambda *a, **k: [row])
    source = PhotoSource.resolve(db, dict(conversationId="demo", serverMsgId="81"), row, str)
    directory = tmp_path / "Pictures"
    directory.mkdir()
    name = directory / f"微信图片_{key}_2468_6.jpg"
    return source, data, name, tmp_path / "image-1.jpg"


@pytest.mark.parametrize("original", [True, False])
def test_default_photo_uses_message_time_and_local_id_and_checks_bytes_again(tmp_path, original):
    source, data, new, dest = example(tmp_path, original=original)
    save = PictureSave(new.parent)
    new.write_bytes(data)
    assert save.collect(dest, source.checks, photo=source)
    assert not new.exists() and dest.read_bytes() == data
    assert source.matches(dest) == original
    assert source.matches(dest, receipt=save.receipt)
    dest.write_bytes(data[:-3] + b"xxx")
    assert not source.matches(dest, receipt=save.receipt)


def test_reencoded_windows_jpeg_with_fixed_trailer(tmp_path):
    source, data, new, dest = example(tmp_path)
    save = PictureSave(new.parent)
    new.write_bytes(data + b"x" * 25)
    assert not save.collect(dest, source.checks, photo=source)
    new.write_bytes(data + b"x" * 24)
    assert save.collect(dest, source.checks, photo=source)
    assert source.matches(dest, receipt=save.receipt)


@pytest.mark.parametrize("case", ["old", "adjacent", "different-time", "ambiguous", "record",
                                   "malformed", "dimensions", "size", "hd", "same-length",
                                   "small-thumb", "no-ids", "non-photo-name", "link"])
def test_default_photo_never_guesses_from_nearby_files(tmp_path, case):
    original = case in ("old", "adjacent", "different-time", "ambiguous", "record", "link")
    source, data, new, dest = example(tmp_path, original=original, hd=case == "hd",
                                      delta=300 if case == "size" else 13,
                                      thumb=(12, 16) if case == "small-thumb" else (120, 160))
    if case == "old":
        new.write_bytes(data)
    save = PictureSave(new.parent)
    if case == "adjacent":
        new = new.with_name(new.name.replace("2468_6", "2469_6"))
    elif case == "different-time":
        new = new.with_name("微信图片_20240101010101_2468_6.jpg")
    elif case == "ambiguous":
        new.with_name(new.name.replace("2468_6", "2469_6")).write_bytes(data)
    elif case == "malformed":
        data = b"x" * len(data)
    elif case == "dimensions":
        data = jpeg((320, 240))
    elif case == "no-ids":
        source = PhotoSource(0, source.checks)
    elif case == "same-length":
        data = data + b"y" * 13
    elif case == "non-photo-name":
        new = new.with_name("微信图片_" + time.strftime("%Y-%m-%d_%H%M%S") + "_011.jpg")
    if case == "link":
        path = tmp_path / "other.jpg"
        path.write_bytes(data)
        new.symlink_to(path)
    else:
        new.write_bytes(data)
    assert not save.collect(dest, source.checks, photo=None if case == "record" else source)
    assert not dest.exists() and new.is_file() and save.receipt is None


def test_local_photo_check_needs_a_fresh_enabled_unique_room(tmp_path):
    room = "demo"
    request = tmp_path / "photo-check.json"
    args = {"room": hashlib.sha256(room.encode()).hexdigest(), "serverId": "789"}
    names = {room: "Demo"}
    for active, mapping in [(set(), names), ({room}, {**names, "other": "Demo"})]:
        request.write_text(json.dumps(args))
        assert record_check(tmp_path, active, mapping, photo=True) is None
    request.write_text(json.dumps(args))
    assert record_check(tmp_path, {room}, names, photo=True, now=time.time() + 180) is None
    request.write_text(json.dumps(args))
    assert record_check(tmp_path, {room}, names) is None
    assert record_check(tmp_path, {room}, names, photo=True) == (room, "Demo", "789")
    assert record_check(tmp_path, {room}, names, photo=True) is None


@pytest.mark.parametrize("case", ["ok", "changed", "too-far", "busy", "stale", "detached"])
def test_exact_photo_can_be_just_above_view_and_restores_bottom(monkeypatch, tmp_path, case):
    import sys
    from adapters.windows_wechat import managed
    source, data, _, _ = example(tmp_path, original=True)
    state = dict(room="Demo", pages=0, bottom=0, clicks=0, lookups=0)
    monkeypatch.setitem(sys.modules, "wechatauto.uia_driver", SimpleNamespace(_clean_chat_name=str.strip))

    class ChatInput:
        @property
        def Name(self):
            if case == "detached" and state["pages"]:
                raise OSError("control disappeared")
            return "Demo" if case == "stale" else state["room"]

    def full_lookup():
        state["lookups"] += 1
        return state["room"]
    stop = threading.Event()
    photo = SimpleNamespace(ClassName="mmui::ChatImageItemView", Name="图片")
    text = SimpleNamespace(ClassName="mmui::ChatTextItemView", Name="图片")
    monkeypatch.setitem(sys.modules, "win32api", SimpleNamespace(SetCursorPos=lambda pos: None))
    monkeypatch.setitem(sys.modules, "win32gui", SimpleNamespace(GetCursorPos=lambda: (1, 1)))
    monkeypatch.setattr(managed, "idle_seconds", lambda: 2)

    def bottom(**kw):
        state["bottom"] += 1

    def scroll(hwnd, panel, direction, steps):
        assert direction == 1 and steps <= 3
        state["pages"] += 1
        if case in ("changed", "stale", "detached"):
            state["room"] = "elsewhere"
        if case == "busy":
            stop.set()
        return True

    def image(hwnd, row, folder):
        assert row is photo and state["room"] == "Demo" and not stop.is_set()
        state["clicks"] += 1
        path = folder / "image.jpg"
        path.write_bytes(data)
        return path

    ui = SimpleNamespace(current_chat=full_lookup, _chat_input=ChatInput, ensure_window=lambda **kw: True,
                         scroll_message_list_to_bottom=bottom, _message_list=lambda: True)
    view = RecordViewer(SimpleNamespace(main_hwnd=1, _get_uia=lambda: ui), None, "Demo", True, stop)
    monkeypatch.setattr(view, "_owns", lambda h: h == 1 and not stop.is_set())
    monkeypatch.setattr(view, "_visible", lambda p: [text] if case == "too-far" or not state["pages"]
                        else [photo, text])
    monkeypatch.setattr(view, "_check_previews", lambda p: None)
    monkeypatch.setattr(view, "_image", image)
    monkeypatch.setattr(view, "_page", scroll)
    result = view.photo(source, tmp_path)
    assert 0 < state["pages"] <= 8
    assert state["bottom"] == (2 if case in ("ok", "too-far") else 1)
    assert state["clicks"] == (case == "ok")
    assert bool(result) == (case == "ok")
    assert state["lookups"] <= 3
    if case == "ok":
        assert state["lookups"] >= 1  # always fully resolve the target before clicking


def test_photo_burst_uses_two_scoped_neighbours_when_only_one_picture_fits():
    from adapters.windows_wechat.managed import locate_photo

    def text(i):
        return dict(type="文本", content="demo-" + str(i), sort_seq=200-i)

    target = dict(type="图片", local_id=26, shard="demo", sort_seq=178)
    newer = dict(target, local_id=27, sort_seq=179)
    history = [text(i) for i in range(32)]
    history[21:23] = [newer, target]
    raw = '<msg><img length="123" md5="' + '5' * 32 + '"/></msg>'
    db = SimpleNamespace(get_messages=lambda *a, **kw: list(reversed(history)),
                         get_message_row=lambda *a, **kw: dict(content=raw, server_id=123, create_time=1700000000))
    anchors = {}
    source = PhotoSource.resolve(db, dict(conversationId="demo", serverMsgId="123"),
                                 target, str, anchors=anchors)
    assert source.index == 1 and anchors["demo-23"] == -1
    image = ("mmui::ChatImageItemView", "图片")
    lines = lambda *ids: [("mmui::ChatTextItemView", "demo-" + str(i)) for i in ids]
    # The newer image alone is not the target, regardless of how much space it occupies.
    assert locate_photo([image] + lines(20, 19, 18), [0], source.index, anchors)[0] is None
    # Two texts before the older image identify its row even after the newer one leaves.
    assert locate_photo(lines(24, 23) + [image], [2], source.index, anchors)[0] == 2
    assert locate_photo(lines(23) + [image], [1], source.index, anchors)[0] is None
    assert locate_photo(lines(24, 23) + [("mmui::ChatTextItemView", "图片")], [], 1, anchors)[0] is None
    assert locate_photo(lines(5, 4, 3), [], 1, anchors)[1] > 3
    assert locate_photo(lines(26, 25, 24), [], 1, anchors)[1] < 0
    assert locate_photo([image, image], [0, 1], 1, {})[0] == 0
