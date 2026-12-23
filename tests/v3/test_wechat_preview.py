"""Windows ordinary image exports are identified by the WeChat message, not save time."""
import hashlib
import io
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from adapters.windows_wechat.v3.bridge import _foreground
from adapters.windows_wechat.v3.preview import (
    PhotoSource,
    PictureSave,
    RecordViewer,
    preview_windows,
)


@pytest.mark.parametrize("interrupted", [False, True])
def test_timeout_only_closes_this_exports_save_dialog_then_preview(monkeypatch, interrupted):
    old = ("Qt51514QWindowIcon", "图片和视频")
    windows = {1: ("main", ""), 2: old, 3: ("#32770", "保存")}
    closed, restored, focus = [], [], [1]

    def close(h, msg, *_):
        assert msg == 16
        closed.append(h)
        windows.pop(h)
        if focus[0] == h:
            focus[0] = 0

    gui = SimpleNamespace(IsWindow=windows.__contains__, IsWindowVisible=windows.__contains__, PostMessage=close,
                          EnumWindows=lambda f, a: [f(h, a) for h in windows], GetForegroundWindow=lambda: focus[0],
                          GetClassName=lambda h: windows[h][0], GetWindowText=lambda h: windows[h][1],
                          IsWindowEnabled=lambda _: True, SetForegroundWindow=restored.append)
    monkeypatch.setitem(sys.modules, "win32gui", gui)
    monkeypatch.setitem(sys.modules, "win32con", SimpleNamespace(WM_CLOSE=16))
    monkeypatch.setitem(sys.modules, "uiautomation", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "win32process", SimpleNamespace(GetWindowThreadProcessId=lambda h: (1, 8 if h == 7 else 9)))
    with pytest.raises(TimeoutError), preview_windows(SimpleNamespace(main_hwnd=1, pid=9), images=True):
        windows.update({4: old, 5: ("#32770", "保存"), 6: ("#32770", "私密对话"), 7: old})
        focus[0] = 6
        assert _foreground() == "fg=#32770"
        focus[0] = 5
        assert _foreground() == "fg=#32770:保存"
        if interrupted:
            focus[0] = 7
        raise TimeoutError
    assert closed == [5, 4] and restored == ([] if interrupted else [1])


def jpeg(size=(240, 320)):
    Image = pytest.importorskip("PIL.Image")
    out = io.BytesIO()
    Image.new("RGB", size, "gray").save(out, "JPEG")
    return out.getvalue()


def example(tmp_path, *, original=False, hd=False, delta=13, thumb=(120, 160)):
    data = b"original image" if original else jpeg()
    stamp = int(time.time()) - 80
    key = time.strftime("%Y%m%d%H%M%S", time.localtime(stamp))
    row = {"type": "图片", "local_id": 2468, "shard": "main", "sort_seq": 500, "create_time": stamp}
    content = data if original else data + b"x" * delta
    digest = hashlib.md5(content, usedforsecurity=False).hexdigest()
    xml = (f'<msg><img md5="{digest}" length="{len(content)}" '
           f'cdnthumbwidth="{thumb[0]}" cdnthumbheight="{thumb[1]}" '
           f'hdlength="{len(content) if hd else 0}" hevc_mid_size="100"/></msg>')
    db = SimpleNamespace(get_message_row=lambda *a, **k: dict(row, content=xml, server_id=81),
                         get_messages=lambda *a, **k: [row])
    source = PhotoSource.resolve(db, {"conversationId": "demo", "serverMsgId": "81"}, row, str)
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
    with_trailer = data + b"w" * 24
    assert len(with_trailer) == source.checks[0][0]
    assert hashlib.md5(with_trailer, usedforsecurity=False).hexdigest() != source.checks[0][1]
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

    for default_name in ("微信图片_20260101100000_1111_6.jpg", r"C:\Users\alice\Pictures\微信图片_20260101100000_1111_6"):
        posted.clear()
        set_values.clear()
        pat = _ValuePat(default_name)
        edit = SimpleNamespace(Exists=lambda t=0: True, NativeWindowHandle=77, GetValuePattern=lambda p=pat: p)
        dlg = SimpleNamespace(EditControl=lambda e=edit, **kw: e)
        view = RecordViewer(SimpleNamespace(pid=1), None, "Demo", True, threading.Event())
        view.photo_source = PhotoSource(0, ((100, "a" * 32),), export_id="20260101100500_2222")
        monkeypatch.setattr(view, "_save_dialog", lambda p, d: True)
        res = view._write_dialog(dlg, 10, 20, tmp_path)
        assert res is None
        assert view.stale_preview is True
        assert view.stats.get("stale_preview") == 1
        assert not set_values and not posted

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



@pytest.mark.parametrize("case", ["ok", "changed", "too-far", "busy", "stale", "detached"])
def test_exact_photo_can_be_just_above_view_and_restores_bottom(monkeypatch, tmp_path, case):
    import sys

    from adapters.windows_wechat import managed
    source, data, _, _ = example(tmp_path, original=True)
    state = {"room": "Demo", "pages": 0, "bottom": 0, "clicks": 0, "lookups": 0}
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
        return {"type": "文本", "content": "demo-" + str(i), "sort_seq": 200-i}

    target = {"type": "图片", "local_id": 26, "shard": "demo", "sort_seq": 178}
    newer = dict(target, local_id=27, sort_seq=179)
    history = [text(i) for i in range(32)]
    history[21:23] = [newer, target]
    raw = '<msg><img length="123" md5="' + '5' * 32 + '"/></msg>'
    db = SimpleNamespace(get_messages=lambda *a, **kw: list(reversed(history)),
                         get_message_row=lambda *a, **kw: {"content": raw, "server_id": 123, "create_time": 1700000000})
    anchors = {}
    source = PhotoSource.resolve(db, {"conversationId": "demo", "serverMsgId": "123"}, target, str, anchors=anchors)
    assert source.index == 1 and anchors["demo-23"] == -1
    image = ("mmui::ChatImageItemView", "图片")
    def lines(*ids): return [("mmui::ChatTextItemView", "demo-" + str(i)) for i in ids]
    # The newer image alone is not the target, regardless of how much space it occupies.
    assert locate_photo([image] + lines(20, 19, 18), [0], source.index, anchors)[0] is None
    # Two texts before the older image identify its row even after the newer one leaves.
    assert locate_photo(lines(24, 23) + [image], [2], source.index, anchors)[0] == 2
    assert locate_photo(lines(23) + [image], [1], source.index, anchors)[0] is None
    assert locate_photo(lines(24, 23) + [("mmui::ChatTextItemView", "图片")], [], 1, anchors)[0] is None
    assert locate_photo(lines(5, 4, 3), [], 1, anchors)[1] > 3
    assert locate_photo(lines(26, 25, 24), [], 1, anchors)[1] < 0
    assert locate_photo([image, image], [0, 1], 1, {})[0] == 0


@pytest.mark.parametrize("failure", ["stale", "timeout", "changed", "stopped", "success"])
def test_only_reused_unchanged_preview_gets_a_bounded_recheck(monkeypatch, tmp_path, failure):
    from adapters.windows_wechat import managed
    bounds = SimpleNamespace(left=10, top=10, right=120, bottom=160)
    target = SimpleNamespace(BoundingRectangle=bounds, ClassName="mmui::ChatImageItemView", Name="图片")
    stop = threading.Event()
    owner = SimpleNamespace(main_hwnd=7)
    dl = SimpleNamespace(_find_preview_button=lambda *_: True)
    view = RecordViewer(owner, dl, "Demo", True, stop)
    view.ui = SimpleNamespace(current_chat=lambda: "Demo")
    calls = []
    monkeypatch.setattr(view, "_owns", lambda *_: not stop.is_set())
    monkeypatch.setattr(stop, "wait", lambda *_: stop.is_set())

    def opened(self, hwnd, row, folder):
        self.reused[8] = hwnd
        return self._save_preview(8, None, folder)

    def saved(self, preview, ctrl, folder):
        calls.append(preview)
        if failure == "stopped":
            stop.set()
        if failure == "changed":
            bounds.top += 5
        if failure == "timeout":
            view.deadline = time.monotonic()
        if failure == "success" and len(calls) == 2:
            return tmp_path / "confirmed.jpg"
        self.stale_preview = True
        return None

    monkeypatch.setattr(managed.RecordViewer, "_image", opened)
    monkeypatch.setattr(managed.RecordViewer, "_save_preview", saved)
    actual = view._image(7, target, tmp_path)
    assert bool(actual) == (failure == "success")
    assert len(calls) == {"stale": 4, "changed": 2, "timeout": 1, "stopped": 1, "success": 2}[failure]


def test_no_second_full_scan_on_terminal_timeout_and_temp_removed(tmp_path):
    from adapters.windows_wechat.v3.capture import Capture
    from adapters.windows_wechat.v3.messages import row_key
    from evals.v3.desktop_fixture import ROOM

    from .test_wechat_media import photo, source

    chat, entry = source(tmp_path, photo(b"demo"))
    root = tmp_path / "captures"
    class Timeout:
        def __init__(self):
            self.stats = {"deadline": 1}
        def photo(self, src, folder):
            (folder / "partial.jpg").write_bytes(b"partial")
    export = Capture(chat, ROOM, root, viewer=lambda _: Timeout())
    assert export(row_key(entry), ("1",)) == {}
    assert not list(root.iterdir())
