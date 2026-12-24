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


def test_reencoded_windows_jpeg_with_exact_size_and_24_byte_trailer(tmp_path):
    source, data, new, dest = example(tmp_path, delta=24)
    save = PictureSave(new.parent)
    # Construct a plain-ending file with identical size (no EOI at -26:-24).
    plain_wrong = data[:-2] + b"y" * 24 + b"\xff\xd9"
    assert len(plain_wrong) == source.checks[0][0]
    new.write_bytes(plain_wrong)
    assert not save.collect(dest, source.checks, photo=source)
    # Re-encoded JPEG + 24-byte WeChat trailer landing on the exact XML byte length is accepted.
    with_trailer = data + b"x" * 24
    assert len(with_trailer) == source.checks[0][0]
    new.write_bytes(with_trailer)
    assert save.collect(dest, source.checks, photo=source)
    assert source.matches(dest, receipt=save.receipt)


def test_exact_size_trailer_gate_without_pil(monkeypatch, tmp_path):
    import sys
    import types

    class _FakeImg:
        size = (240, 320)
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def load(self): pass

    fake_image_mod = types.ModuleType("PIL.Image")
    fake_image_mod.DecompressionBombError = ValueError
    fake_image_mod.open = lambda *a, **k: _FakeImg()
    fake_pil = types.ModuleType("PIL")
    fake_pil.Image = fake_image_mod
    monkeypatch.setitem(sys.modules, "PIL", fake_pil)
    monkeypatch.setitem(sys.modules, "PIL.Image", fake_image_mod)

    stamp = int(time.time()) - 80
    key = time.strftime("%Y%m%d%H%M%S", time.localtime(stamp))
    jpeg_body = b"\xff\xd8" + b"\x00" * 400 + b"\xff\xd9"
    with_trailer = jpeg_body + b"\x35\x3d\xd9\x0b\x00\x00\x00\x00" + b"\x11" * 16
    xml_md5 = hashlib.md5(b"different-original-bytes", usedforsecurity=False).hexdigest()
    xml = (f'<msg><img md5="{xml_md5}" length="{len(with_trailer)}" '
           f'cdnthumbwidth="120" cdnthumbheight="160" hdlength="0" hevc_mid_size="100"/></msg>')
    row = dict(type="图片", local_id=2468, shard="main", sort_seq=500, create_time=stamp)
    db = SimpleNamespace(get_message_row=lambda *a, **k: dict(row, content=xml, server_id=81),
                         get_messages=lambda *a, **k: [row])
    source = PhotoSource.resolve(db, dict(conversationId="demo", serverMsgId="81"), row, str)
    directory = tmp_path / "Pictures"
    directory.mkdir()
    new = directory / f"微信图片_{key}_2468_6.jpg"
    dest = tmp_path / "image-1.jpg"
    save = PictureSave(directory)

    # Same size without 24-byte trailer must be rejected.
    plain_same = b"\xff\xd8" + b"\x00" * (len(with_trailer) - 4) + b"\xff\xd9"
    new.write_bytes(plain_same)
    assert not save.collect(dest, source.checks, photo=source)

    # Same size with 24-byte trailer must pass and verify with receipt.
    new.write_bytes(with_trailer)
    assert save.collect(dest, source.checks, photo=source)
    assert source.matches(dest, receipt=save.receipt)


def test_write_dialog_rejects_stale_preview_before_saving(monkeypatch, tmp_path):
    import sys

    posted = []
    set_values = []
    win32gui = SimpleNamespace(
        GetDlgItem=lambda d, i: 99,
        IsChild=lambda d, c: True,
        GetWindowText=lambda h: "&Save",
        PostMessage=lambda *a: posted.append(a),
        SendMessage=lambda *a: None,
        IsWindowVisible=lambda h: False,
        GetForegroundWindow=lambda: 0,
    )
    monkeypatch.setitem(sys.modules, "win32gui", win32gui)

    class _ValuePat:
        def __init__(self, val):
            self.Value = val
        def SetValue(self, v):
            set_values.append(v)
            self.Value = v

    for default_name in (
        "微信图片_20260101100000_1111_6.jpg",
        r"C:\Users\alice\Pictures\微信图片_20260101100000_1111_6",
    ):
        posted.clear()
        set_values.clear()
        pat = _ValuePat(default_name)
        edit = SimpleNamespace(
            Exists=lambda t=0: True,
            NativeWindowHandle=77,
            GetValuePattern=lambda p=pat: p,
        )
        dlg = SimpleNamespace(EditControl=lambda **kw: edit)
        view = RecordViewer(SimpleNamespace(pid=1), None, "Demo", True, threading.Event())
        view.photo_source = PhotoSource(0, ((100, "a" * 32),), export_id="20260101100500_2222")
        monkeypatch.setattr(view, "_save_dialog", lambda p, d: True)
        res = view._write_dialog(dlg, 10, 20, tmp_path)
        assert res is None
        assert view.stale_preview is True
        assert view.stats.get("stale_preview") == 1
        assert not set_values and not posted


def test_reused_preview_rechecks_toolbar_quickly_and_retries_stale_preview(monkeypatch, tmp_path):
    import sys

    monkeypatch.setitem(sys.modules, "win32gui", SimpleNamespace(GetForegroundWindow=lambda: 20))
    monkeypatch.setitem(sys.modules, "uiautomation", SimpleNamespace(ControlFromHandle=lambda h: None))

    rechecks = []
    class _DL:
        def _find_preview_button(self, ctrl, names):
            return None if ctrl == "shell" else None
        def _preview_windows(self, recheck=True):
            rechecks.append(recheck)
            return []

    view = RecordViewer(SimpleNamespace(pid=1), _DL(), "Demo", True, threading.Event(), timeout=10)
    view.reused[20] = 10
    monkeypatch.setattr(view, "_owns", lambda h, pt=None: h == 20)
    t0 = time.monotonic()
    assert view._save_preview(20, "shell", tmp_path) is None
    elapsed = time.monotonic() - t0
    assert rechecks == [True]
    assert elapsed < 0.8

    # Stale preview inside _image triggers a retry on the reused preview window.
    saved_file = tmp_path / "image-1.jpg"
    saved_file.write_bytes(b"ok")
    attempts = []

    class _DL2:
        def _preview_windows(self, recheck=False):
            return [(20, SimpleNamespace(ProcessId=1))]

    view2 = RecordViewer(SimpleNamespace(pid=1, _input=SimpleNamespace(real_click=lambda *a: None)),
                         _DL2(), "Demo", True, threading.Event(), timeout=10)
    view2.details.add(10)
    view2.previous_previews.add(20)
    monkeypatch.setattr(view2, "_owns", lambda h, pt=None: h in (10, 20))
    monkeypatch.setattr(view2, "_content_points", lambda h, r: [(50, 50)])
    monkeypatch.setattr(view2, "_leave", lambda h: None)
    monkeypatch.setattr(time, "sleep", lambda s: None)

    def fake_save_preview(preview, control, folder):
        attempts.append(preview)
        if len(attempts) == 1:
            view2.stale_preview = True
            return None
        return saved_file

    monkeypatch.setattr(view2, "_save_preview", fake_save_preview)
    row = SimpleNamespace(
        ClassName="mmui::ChatImageItemView",
        Name="图片",
        BoundingRectangle=SimpleNamespace(left=0, top=0, right=100, bottom=100),
    )
    assert view2._image(10, row, tmp_path) == saved_file
    assert len(attempts) == 2
    assert view2.stats.get("stale_retry") == 1

    # When reused preview stays stale even after waiting, re-click the exact unchanged row once.
    attempts3 = []
    clicks3 = []
    view3 = RecordViewer(SimpleNamespace(pid=1, _input=SimpleNamespace(real_click=lambda *a: clicks3.append(a))),
                         _DL2(), "Demo", True, threading.Event(), timeout=10)
    view3.details.add(10)
    view3.previous_previews.add(20)
    monkeypatch.setattr(view3, "_owns", lambda h, pt=None: h in (10, 20))
    monkeypatch.setattr(view3, "_content_points", lambda h, r: [(50, 50)])
    monkeypatch.setattr(view3, "_leave", lambda h: None)
    monkeypatch.setattr(time, "sleep", lambda s: None)

    def fake_save_preview3(preview, control, folder):
        attempts3.append(preview)
        if len(attempts3) <= 2:
            view3.stale_preview = True
            return None
        return saved_file

    monkeypatch.setattr(view3, "_save_preview", fake_save_preview3)
    assert view3._image(10, row, tmp_path) == saved_file
    assert len(attempts3) == 3
    assert len(clicks3) == 2
    assert view3.stats.get("stale_reclick") == 1

    # If the row shifted while waiting to re-click, abort safely without clicking.
    attempts4 = []
    clicks4 = []
    shifted_row = SimpleNamespace(
        ClassName="mmui::ChatImageItemView",
        Name="图片",
        BoundingRectangle=SimpleNamespace(left=0, top=0, right=100, bottom=100),
    )
    view4 = RecordViewer(SimpleNamespace(pid=1, _input=SimpleNamespace(real_click=lambda *a: clicks4.append(a))),
                         _DL2(), "Demo", True, threading.Event(), timeout=10)
    view4.details.add(10)
    view4.previous_previews.add(20)
    monkeypatch.setattr(view4, "_owns", lambda h, pt=None: h in (10, 20))
    monkeypatch.setattr(view4, "_content_points", lambda h, r: [(50, 50)])
    monkeypatch.setattr(view4, "_leave", lambda h: shifted_row.__setattr__(
        "BoundingRectangle", SimpleNamespace(left=0, top=40, right=100, bottom=140)))
    monkeypatch.setattr(time, "sleep", lambda s: None)

    def fake_save_preview4(preview, control, folder):
        attempts4.append(preview)
        view4.stale_preview = True
        return None

    monkeypatch.setattr(view4, "_save_preview", fake_save_preview4)
    assert view4._image(10, shifted_row, tmp_path) is None
    assert len(clicks4) == 1
    assert not view4.stats.get("stale_reclick")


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


def test_leave_dismisses_late_owned_save_dialog_even_after_deadline(monkeypatch):
    import sys

    closed_order = []
    visible = {100: True, 200: True, 300: True, 400: True}
    enabled = {100: False, 200: True, 300: True, 400: True}
    owners = {100: 0, 200: 100, 300: 999, 400: 100}
    classes = {100: "Qt51514QWindowIcon", 200: "#32770", 300: "#32770", 400: "#32770"}
    pids = {100: 42, 200: 42, 300: 42, 400: 99}  # 300: other owner; 400: other pid
    fg = {"hwnd": 200}

    def post_message(hwnd, msg, wparam, lparam):
        if msg == 0x0010:
            closed_order.append(hwnd)
            visible[hwnd] = False
            if hwnd == 200:
                enabled[100] = True
                fg["hwnd"] = 0  # foreground did not snap back to 100

    fake_gui = SimpleNamespace(
        EnumWindows=lambda cb, param: [cb(h, param) for h in list(visible)],
        GetForegroundWindow=lambda: fg["hwnd"],
        IsWindow=lambda h: h in visible,
        IsWindowVisible=lambda h: visible.get(h, False),
        IsWindowEnabled=lambda h: enabled.get(h, False),
        GetClassName=lambda h: classes.get(h, ""),
        GetWindow=lambda h, cmd: owners.get(h, 0),
        PostMessage=post_message,
    )
    fake_proc = SimpleNamespace(GetWindowThreadProcessId=lambda h: (1, pids.get(h, 0)))
    fake_con = SimpleNamespace(GW_OWNER=4, WM_CLOSE=0x0010)
    monkeypatch.setitem(sys.modules, "win32gui", fake_gui)
    monkeypatch.setitem(sys.modules, "win32process", fake_proc)
    monkeypatch.setitem(sys.modules, "win32con", fake_con)

    view = RecordViewer(SimpleNamespace(pid=42, main_hwnd=1), None, "Demo", True, threading.Event(), timeout=-1)
    view._leave(100)

    # Owned #32770 (200) is closed first, then preview (100); unrelated dialogs (300, 400) untouched.
    assert closed_order == [200, 100]
    assert visible[300] is True and visible[400] is True
    assert view.stats.get("cleanup_save_dialog") == 1
    assert view.stats.get("cleanup_preview") == 1
