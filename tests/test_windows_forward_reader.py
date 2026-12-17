"""Exercise the desktop reader without opening WeChat or a network connection."""
import base64
import hashlib
import html
from pathlib import Path

import pytest

from adapters.windows_wechat.managed import ForwardRecord, attach_forward_images
from test_nested_forward import card, item, long_card, nest, record, say
from wechat_agent.core.preprocess import parse_wechat_appmsg_xml

FIRST = b"\xff\xd8\xfffirst"
SECOND = b"\xff\xd8\xffsecond"


def image_file(data):
    return item(2, "<fullmd5>" + hashlib.md5(data).hexdigest() + "</fullmd5>"
                f"<datasize>{len(data)}</datasize><path>do-not-open</path>")


def document():
    return card(record(nest(record(say("example"), nest(record(image_file(FIRST))))),
                       say("A & B"), image_file(SECOND)))


def encode(path):
    return base64.b64encode(Path(path).read_bytes()).decode(), "image/jpeg"


class Desktop:
    def __init__(self, sources):
        self.sources = sources
        self.requests = []

    def export(self, record, folder):
        self.requests.append(record.title)
        for key, data in self.sources.items():
            if data is None:
                raise RuntimeError("desktop unavailable")
            target = Path(folder) / f"export-{len(self.requests)}.jpg"
            target.write_bytes(data)
            yield key, target


def payload(raw):
    return dict(rawPayload=raw, rawMsgType="文件/链接/卡片", serverMsgId="123", conversationId="demo")


def test_viewer_and_server_agree_on_path_even_after_long_text():
    raw = long_card("long " * 40)
    assert ForwardRecord.parse(raw).paths == parse_wechat_appmsg_xml(raw).forward_paths == ("1.1.38", "2")
    inner = record(image_file(FIRST))
    for sub in [inner, html.escape(inner), html.escape(html.escape(inner)), "<![CDATA[" + inner + "]]>"]:
        raw = card(record(nest(sub), image_file(SECOND)), cdata=False)
        assert ForwardRecord.parse(raw).paths == ("1.1", "2")


@pytest.mark.parametrize("source", [b"wrong", SECOND, b""])
def test_forward_export_binds_only_verified_images_and_cleans_temp_files(tmp_path, source):
    event = payload(document())
    desktop = Desktop({"1.2.1": source, "3": SECOND})
    attach_forward_images(event, desktop, encode, tmp_path)
    assert [a["recordPath"] for a in event["forwardImages"]] == ["3"]
    assert base64.b64decode(event["forwardImages"][0]["imageBase64"]) == SECOND
    assert not list(tmp_path.iterdir())


def test_quoted_record_uses_verified_source_and_retains_prior_successes(tmp_path):
    xml = ("<msg><appmsg><type>57</type><title>read this</title><refermsg><type>49</type>"
           "<svrid>789</svrid><content>stub</content></refermsg></appmsg></msg>")
    event = payload(xml)
    desktop = Desktop({"1.2.1": FIRST, "3": None})
    attach_forward_images(event, desktop, encode, tmp_path, source=("123", document()))
    assert not desktop.requests
    attach_forward_images(event, desktop, encode, tmp_path, source=("789", document()))
    assert event["forwardSourceServerMsgId"] == "789"
    assert [a["recordPath"] for a in event["forwardImages"]] == ["1.2.1"]
    assert not list(tmp_path.iterdir())


def test_plain_text_preview_or_malformed_xml_never_opens_desktop(tmp_path):
    desktop = Desktop({})
    for e in (dict(payload(document()), rawMsgType="文本"), payload(card(record(say("image [图片]")))),
              payload(document()[:-40]), payload("<msg><appmsg><type>5</type></appmsg></msg>"),
              payload(card(record(item(2, "<path>do-not-open</path>"))))):
        attach_forward_images(e, desktop, encode, tmp_path)
        assert "forwardImages" not in e
    assert not desktop.requests


def test_same_second_other_shard_and_preview_cannot_substitute_for_quoted_card():
    from adapters.windows_wechat.managed import lookup_forward

    class WeChat:
        def get_messages(self, room, limit):
            assert room == "example"
            return [dict(local_id=1, shard="first", type="文件/链接/卡片", create_time=5),
                    dict(local_id=1, shard="second", type="文件/链接/卡片", create_time=5)]

        def get_message_row(self, room, local_id, shard):
            assert room == "example" and shard
            if shard == "first":
                return dict(server_id=321, content=card(record(say("misleading"))))
            return dict(server_id=123, content=document())

    assert lookup_forward(WeChat(), "example", "123", str) == document()
    assert not lookup_forward(WeChat(), "example", "456", str)
    assert not lookup_forward(WeChat(), "example", "0", str)


def test_only_matching_chat_record_cards_are_clickable():
    from adapters.windows_wechat.managed import record_matches
    title, desc = "示例的聊天记录", "Alice: 会议要点\nBob: [图片]"
    assert record_matches("mmui::ChatBubbleItemView", title + "\n" + desc, title, desc)
    assert not record_matches("mmui::ChatTextItemView", title + "\n" + desc, title, desc)
    assert not record_matches("mmui::ChatBubbleItemView", title + "\n无关消息", title, desc)
    assert not record_matches("mmui::ChatBubbleItemView", "网页\n" + desc, title, desc)


def test_diagnostic_can_only_select_exact_enabled_unique_room_and_expires(tmp_path):
    import json
    import time
    from adapters.windows_wechat.managed import record_check

    room = "example"
    request = tmp_path / "record-check.json"
    target = {"room": hashlib.sha256(room.encode()).hexdigest(), "serverId": "789"}
    names = {room: "Demo"}
    for enabled, mapping in [(set(), names), ({room}, {**names, "other": "Demo"})]:
        request.write_text(json.dumps(target))
        assert record_check(tmp_path, enabled, mapping) is None
    request.write_text(json.dumps(target))
    assert record_check(tmp_path, {room}, names, now=time.time() + 180) is None
    request.write_text(json.dumps(target))
    assert record_check(tmp_path, {room}, names) == (room, "Demo", "789")
    assert record_check(tmp_path, {room}, names) is None


def test_locate_sparse_card_between_unique_neighbors_and_scroll_direction():
    from adapters.windows_wechat.managed import locate_record, message_anchors
    target = ForwardRecord.parse(document())
    history = [dict(type="文本", content="msg-" + str(i)) for i in range(65)]
    history[40] = dict(type="文件/链接/卡片", content=document())
    marks = message_anchors(history, 40)
    lines = lambda ids: [("mmui::ChatTextItemView", "msg-" + str(i)) for i in ids]
    assert locate_record(lines([9, 8, 7]), target, marks) == (None, 1)
    assert locate_record(lines([52, 51, 50]), target, marks) == (None, -1)
    view = lines([42, 41]) + [("mmui::ChatBubbleItemView", "[聊天记录]")] + lines([39, 38])
    assert locate_record(view, target, marks) == (2, 0)
    view[2] = ("mmui::ChatTextItemView", "[聊天记录]")
    assert locate_record(view, target, marks)[0] is None
    view[2] = ("mmui::ChatBubbleItemView", "网页链接")
    assert locate_record(view, target, marks)[0] is None
    assert locate_record([("mmui::ChatBubbleItemView", "[聊天记录]")], target, marks)[0] is None
    anchors = message_anchors([dict(type="文本", content="repeated")] * 6, 3)
    assert not anchors


def test_record_window_recognizes_image_control_with_time_and_name_but_not_quotes():
    from types import SimpleNamespace
    from adapters.windows_wechat.managed import RecordViewer
    assert RecordViewer._is_image(SimpleNamespace(ClassName="mmui::ChatImageItemView", Name="Alice 图片 18:00"))
    assert not RecordViewer._is_image(SimpleNamespace(ClassName="mmui::ChatBubbleReferItemView", Name="Alice 图片 18:00"))
    assert not RecordViewer._is_image(SimpleNamespace(ClassName="mmui::ChatTextItemView", Name="[图片]"))


def test_record_detail_multiple_levels_and_visible_scroll_overlap(tmp_path):
    from types import SimpleNamespace
    from adapters.windows_wechat.managed import RecordViewer
    def sub(content):
        return item(17, "<datatitle>群聊的聊天记录</datatitle><recordxml>" + content + "</recordxml>")
    raw = card(record(sub(record(sub(record(image_file(FIRST))))), image_file(SECOND)))
    photo = lambda top: SimpleNamespace(ClassName="mmui::ChatImageItemView", Name="Alice 图片 18:00",
                                       BoundingRectangle=SimpleNamespace(top=top))
    bubble = SimpleNamespace(ClassName="mmui::ChatBubbleItemView", Name="Alice [聊天记录] 17:00",
                             BoundingRectangle=SimpleNamespace(top=0))

    class Viewer(RecordViewer):
        def __init__(self):
            super().__init__(None, None, "Demo", True, None)
            self.opened, self.closed = [], []

        def _owns(self, hwnd, point=None):
            return True

        def _visible(self, panel):
            return {1: [bubble, photo(100)], 2: [bubble], 3: [photo(0)]}[panel]

        def _open_record(self, hwnd, row, title, desc, **kwargs):
            self.opened.append(hwnd + 1)
            return hwnd + 1, hwnd + 1

        def _close(self, hwnd):
            self.closed.append(hwnd)

        def _image(self, hwnd, row, folder):
            dest = folder / "image.jpg"
            dest.write_bytes(FIRST if hwnd == 3 else SECOND)
            return dest

        def _page(self, *args):
            return False

        def export(self, record, folder):
            yield from self._read(1, 1, record.entries, record, folder)

    event = payload(raw)
    viewer = Viewer()
    attach_forward_images(event, viewer, encode, tmp_path)
    assert viewer.opened == [2, 3] and viewer.closed == [3, 2]
    assert [part["recordPath"] for part in event["forwardImages"]] == ["1.1.1", "2"]
    assert not list(tmp_path.iterdir())


def test_scroll_through_an_image_only_screen_keeps_direction():
    from adapters.windows_wechat.managed import locate_record
    target = ForwardRecord.parse(document())
    images = [("mmui::ChatImageItemView", "图片")] * 6
    assert locate_record(images, target, {}, last=-1) == (None, -1)
    assert locate_record(images, target, {}, last=1) == (None, 1)
    assert locate_record([("mmui::ChatTextItemView", "after")], target, {"after": 40}, last=-1) == (None, 1)


def test_record_input_is_confined_to_the_requested_wechat_detail_window(monkeypatch):
    import sys
    from types import SimpleNamespace
    from adapters.windows_wechat.managed import RecordViewer
    posts = []
    fake = SimpleNamespace(GetClientRect=lambda hwnd: (0, 0, 400, 600),
                           ScreenToClient=lambda hwnd, point: (point[0] - 100, point[1] - 100),
                           PostMessage=lambda *args: posts.append(args), IsWindowEnabled=lambda hwnd: True)
    monkeypatch.setitem(sys.modules, "win32gui", fake)
    view = RecordViewer(None, None, "test", True, None)
    view.details.add(7)
    monkeypatch.setattr(view, "_owns", lambda hwnd, point=None: hwnd in (7, 9))
    assert not view._detail_input(9, (120, 120))
    assert not view._detail_input(7, (510, 110))
    assert not posts
    assert view._detail_input(7, (110, 150))
    assert [row[1] for row in posts][-2:] == [0x201, 0x202]
    assert all(row[0] == 7 and row[-1] == 10 + (50 << 16) for row in posts)
    assert view._detail_input(7, (110, 150), wheel=-120)
    assert posts[-1] == (7, 0x20a, ((-120 & 0xffff) << 16), 110 + (150 << 16))
    monkeypatch.setattr(view, "_owns", lambda *args: False)
    assert not view._detail_input(7, (110, 150))


def test_detail_click_retries_only_within_the_same_visible_row():
    from types import SimpleNamespace
    from adapters.windows_wechat.managed import RecordViewer
    viewer = RecordViewer(None, None, "test", True, None)
    viewer.details.add(7)
    viewer.ui = SimpleNamespace(_row_content_point=lambda r: (320, 200))
    row = SimpleNamespace(BoundingRectangle=SimpleNamespace(left=50, right=600, top=140, bottom=260))
    assert viewer._content_points(7, row) == [(320, 200), (160, 210)]
    assert viewer._content_points(9, row) == [(320, 200)]
    row.BoundingRectangle.right = 105
    assert viewer._content_points(7, row) == []


def test_real_record_image_prefers_left_bubble_and_top_card_gets_bounded_retry():
    from types import SimpleNamespace
    from adapters.windows_wechat.managed import RecordViewer
    v = RecordViewer(None, None, "t", True, None)
    v.details.add(2)
    v.ui = SimpleNamespace(_row_content_point=lambda r: (400, 195))
    row = SimpleNamespace(ClassName="mmui::ChatImageItemView", Name="Alice 图片",
                          BoundingRectangle=SimpleNamespace(left=50, right=600, top=140, bottom=260))
    assert v._content_points(2, row)[0] == (160, 210)
    row.ClassName, row.Name = "mmui::ChatBubbleItemView", "群聊的聊天记录"
    assert v._content_points(1, row) == [(400, 195), (160, 210)]


def test_preview_export_is_bound_to_active_preview_and_new_private_path(monkeypatch, tmp_path):
    import sys
    from types import SimpleNamespace
    from adapters.windows_wechat.managed import RecordViewer
    state = {"fg": 10, "owner": 10, "target": "", "click": []}

    class Value:
        Value = r"C:\ignore\..\sender-choice.png"

        def SetValue(self, value):
            self.Value = value
            state["target"] = value

    value = Value()
    edit = SimpleNamespace(GetValuePattern=lambda: value, NativeWindowHandle=21, Exists=lambda *a: True)
    dlg = SimpleNamespace(EditControl=lambda **k: edit)
    monkeypatch.setitem(sys.modules, "uiautomation", SimpleNamespace(ControlFromHandle=lambda h: dlg))

    def post(hwnd, msg, *_):
        state["click"].append((hwnd, msg))
        if hwnd == 10 and msg == 0x202:
            state["fg"] = 20
        if hwnd == 22 and msg == 0xf5:
            Path(state["target"]).write_bytes(FIRST)
            state["fg"] = 10

    gui = SimpleNamespace(
        GetForegroundWindow=lambda: state["fg"], GetWindow=lambda h, cmd: state["owner"] if h == 20 else 0,
        GetClassName=lambda h: "#32770" if h == 20 else "Button", GetWindowText=lambda h: "保存(S)",
        GetDlgItem=lambda h, i: 22, IsChild=lambda h, c: h == 20 and c in (21, 22),
        IsWindowEnabled=lambda h: True, IsWindow=lambda h: h != 20 or state["fg"] == 20,
        IsWindowVisible=lambda h: h != 20 or state["fg"] == 20, PostMessage=post,
        ScreenToClient=lambda h, p: p, GetClientRect=lambda h: (0, 0, 800, 600))
    monkeypatch.setitem(sys.modules, "win32gui", gui)
    monkeypatch.setitem(sys.modules, "win32con", SimpleNamespace(GW_OWNER=4, WM_CLOSE=16))
    button = SimpleNamespace(BoundingRectangle=SimpleNamespace(left=310, right=360, top=10, bottom=55))
    dl = SimpleNamespace(_find_preview_button=lambda *a: button)
    import threading
    v = RecordViewer(None, dl, "group", True, threading.Event())
    monkeypatch.setattr(v, "_owns", lambda h, point=None: h == state["fg"] and point is None)
    v.attempts = 1
    path = v._save_preview(10, object(), tmp_path)
    assert path == tmp_path / "image-1.png" and path.read_bytes() == FIRST
    assert state["click"][-1] == (22, 0xf5)
    # Save closes the dialog before the file appears. Windows temporarily
    # has no foreground window. Do not close any other window while waiting.
    v.attempts = 2
    def delayed(hwnd, msg, *args):
        if hwnd == 22 and msg == 0xf5:
            state["fg"] = 0
            return
        post(hwnd, msg, *args)

    def flush(_):
        if state["fg"] == 0:
            Path(state["target"]).write_bytes(SECOND)
            state["fg"] = 10

    monkeypatch.setattr(gui, "PostMessage", delayed)
    monkeypatch.setattr("adapters.windows_wechat.managed.time.sleep", flush)
    path = v._save_preview(10, object(), tmp_path)
    assert path == tmp_path / "image-2.png" and path.read_bytes() == SECOND
    state.update(owner=77, target="", click=[])
    assert v._save_preview(10, object(), tmp_path) is None
    assert state["target"] == "" and not [x for x in state["click"] if x[0] in (20, 21, 22)]
    state.update(fg=99, click=[])
    assert v._save_preview(10, object(), tmp_path) is None
    assert not state["click"]


def test_blocking_export_leaves_inbound_free_and_cannot_race_handoff():
    import queue
    import threading
    from adapters.windows_wechat.managed import RecordSlot
    inbound = queue.Queue()
    stop = threading.Event()
    started, finished = threading.Event(), threading.Event()
    slot = RecordSlot(inbound, stop)
    seen = []

    def work():
        started.set()
        assert finished.wait(2)
        seen.append(slot.is_set())

    inbound.put("record")
    inbound.get()
    assert slot.submit(work)
    assert started.wait(1)
    inbound.put("text")
    assert inbound.get(timeout=.1) == "text"
    inbound.task_done()
    assert inbound.unfinished_tasks == 1
    assert not slot.submit(work)
    slot.yield_desktop()
    finished.set()
    inbound.join()
    assert seen == [True] and not stop.is_set()
    stop.set()
    assert not slot.submit(work)


def test_demand_uses_only_the_outer_question_and_can_use_archived_images():
    from adapters.windows_wechat.managed import needs_record_images
    mixed = card(record(nest(record(say("请识别截图"), image_file(FIRST))), say("周五发布")))
    payload = dict(isGroup=True, mentioned=True, rawPayload="<msg><appmsg><type>57</type>"
                   "<title>总结这段聊天记录</title></appmsg></msg>")
    assert not needs_record_images(payload, mixed)
    payload["rawPayload"] = payload["rawPayload"].replace("总结这段聊天记录", "看下里面的图")
    assert needs_record_images(payload, mixed)
    payload.update(mentioned=False)
    assert not needs_record_images(payload, mixed)
    assert not needs_record_images(dict(isGroup=False, rawPayload=mixed))
    heavy = card(record(image_file(FIRST), image_file(SECOND), say("看看")))
    assert needs_record_images(dict(isGroup=False, rawPayload=heavy))
    assert not needs_record_images(dict(isGroup=True, mentioned=True, rawPayload=heavy))
    assert not needs_record_images(dict(isGroup=False, rawPayload=card(record(say("只有文字")))))
    assert not needs_record_images(dict(isGroup=True, mentioned=True, rawPayload=payload["rawPayload"]),
                                   card(record(item(2))))


def test_wechat_record_cache_exact_binding_nested_indices_and_no_desktop(tmp_path):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from adapters.windows_wechat.managed import RecordFiles, RecordReader
    room = "demo-room"
    db = SimpleNamespace(account_dir=tmp_path)
    stamp = int(datetime(2025, 12, 31, 17, 0, tzinfo=timezone.utc).timestamp())
    row = dict(packed_info=b"\x12\x10abc0123456789abc\x00", server_id=123, create_time=stamp)
    files = RecordFiles.from_row(db, room, row, "123")
    assert files is not None
    parent = tmp_path / "msg/attach" / hashlib.md5(room.encode()).hexdigest() / "2026-01/Rec/abc0123456789abc/Img"
    parent.mkdir(parents=True)
    (parent / "0_1_0").write_bytes(b"client format")
    (parent / "2").write_bytes(SECOND)
    (parent / "1").write_bytes(b"unrelated")
    seen = []

    def decode(file):
        seen.append(Path(file))
        return FIRST

    def unexpected(_):
        raise AssertionError("cache hit cannot open WeChat")

    reader = RecordReader(files, decode, unexpected)
    data = payload(document())
    attach_forward_images(data, reader, encode, tmp_path / "temp")
    assert seen == [parent / "0_1_0"]
    assert [a["recordPath"] for a in data["forwardImages"]] == ["1.2.1", "3"]
    assert reader.stats["from_cache"] == 2
    assert not list((tmp_path / "temp").iterdir())
    assert (parent / "0_1_0").read_bytes() == b"client format"
    assert RecordFiles.from_row(db, room, row, "124") is None
    assert RecordFiles.from_row(db, room, {**row, "packed_info": b"../../abc"}, "123") is None
    more = row["packed_info"] + b"\x00fedcba9876543210"
    assert RecordFiles.from_row(db, room, {**row, "packed_info": more}, "123") is None

    (parent / "0_1_0").unlink()
    (parent / "0_1_0").symlink_to(parent / "1")
    other = RecordFiles.from_row(db, "another-room", row, "123")
    assert not list(other.read(ForwardRecord.parse(document()), tmp_path / "temp", decode, {}))
    assert not list(files.read(ForwardRecord.parse(document()), tmp_path / "temp", decode, {}, skip={"3"}))
    assert seen == [parent / "0_1_0"]


def test_cache_ignores_wrong_content_and_does_not_probe_for_credentials(tmp_path):
    from adapters.windows_wechat.managed import RecordFiles
    record = ForwardRecord.parse(document())
    folder = tmp_path / "cache"
    folder.mkdir()
    source = folder / "0_1_0"
    source.write_bytes(b"client-format")
    stats = {}
    files = RecordFiles(tmp_path, ("cache",))
    assert not list(files.read(record, tmp_path, None, stats))
    assert stats["cache_unreadable"] == 1 and stats["cache_absent"] == 1
    assert not list(files.read(record, tmp_path, lambda path: SECOND, stats))
    assert source.exists()


def test_fast_scroll_only_when_all_visible_anchors_agree_on_distance():
    from adapters.windows_wechat.managed import RecordViewer
    rows = [("mmui::ChatTextItemView", "Alice"), ("mmui::ChatTextItemView", "Bob")]
    view = RecordViewer(None, None, "demo", True, None, anchors={"Alice": 145, "Bob": 146})
    assert view._page_steps(rows, 1, 6) > 24
    assert view._page_steps(rows, -1, 6) == 6
    view.anchors["Bob"] = 2
    assert view._page_steps(rows, 1, 6) == 6
    assert view._page_steps([], 1, 6) == 6


def test_unfinished_record_dialog_must_target_a_vanished_private_folder(tmp_path):
    from adapters.windows_wechat.managed import RecordViewer
    parent = tmp_path / "record-a1b2c3d4"
    target = parent / "image-1.jpg"
    assert RecordViewer._abandoned(str(target), tmp_path)
    assert not RecordViewer._abandoned(str(parent / "other.jpg"), tmp_path)
    assert not RecordViewer._abandoned(str(target), tmp_path / "other")
    assert not RecordViewer._abandoned(str(tmp_path / "record-abc" / "image-1.jpg"), tmp_path)
    parent.mkdir()
    assert not RecordViewer._abandoned(str(target), tmp_path)


def test_fast_scroll_uses_distinct_wheel_steps_not_a_single_large_delta(monkeypatch):
    import sys
    from types import SimpleNamespace
    from adapters.windows_wechat.managed import RecordViewer
    wheel = []
    pos = []
    fake = SimpleNamespace(SetCursorPos=pos.append, GetCursorPos=lambda: pos[0])
    monkeypatch.setitem(sys.modules, "win32api", fake)
    monkeypatch.setattr("adapters.windows_wechat.managed.time.sleep", lambda delay: None)
    view = RecordViewer(None, None, "demo", True, None)
    monkeypatch.setattr(view, "_owns", lambda hwnd, point=None: True)
    view.ui = SimpleNamespace(_mouse_wheel=wheel.append)
    panel = SimpleNamespace(BoundingRectangle=SimpleNamespace(left=10, top=20, right=600, bottom=500))
    assert view._page(1, panel, 1, 24)
    assert wheel == [120] * 24


def test_reactivated_preview_requires_a_verified_click_and_stays_open(monkeypatch, tmp_path):
    import sys
    from types import SimpleNamespace
    from adapters.windows_wechat.managed import RecordViewer
    ui = {"fg": 3, "saves": 0, "closed": []}
    rect = SimpleNamespace(top=20, left=10, bottom=160, right=580)
    row = SimpleNamespace(ClassName="mmui::ChatImageItemView", Name="Alice 图片", BoundingRectangle=rect)
    control = SimpleNamespace(ClassName="mmui::PreviewWindow", ProcessId=42)
    dl = SimpleNamespace(_preview_windows=lambda **kw: [(8, control)])
    viewer = RecordViewer(SimpleNamespace(pid=42), dl, "demo", True, None)
    viewer.previous_previews.add(8)
    viewer.details.add(3)
    fake = SimpleNamespace(GetForegroundWindow=lambda: ui["fg"], IsWindowEnabled=lambda h: True,
                           SetForegroundWindow=lambda h: ui.update(fg=h), IsWindow=lambda h: True)
    monkeypatch.setitem(sys.modules, "win32gui", fake)
    monkeypatch.setitem(sys.modules, "win32process", SimpleNamespace(GetWindowThreadProcessId=lambda h: (1, 42)))
    monkeypatch.setattr("adapters.windows_wechat.managed.time.sleep", lambda delay: None)
    viewer._content_points = lambda h, r: [(120, 100)]
    viewer._click = lambda h, p: ui.update(fg=8) or True
    viewer._owns = lambda h, point=None: h == ui["fg"]
    viewer._close = ui["closed"].append

    def save(h, c, dst):
        ui["saves"] += 1
        assert h == 8 and c is control
        return dst / "test.png"

    viewer._save_preview = save
    assert viewer._image(3, row, tmp_path) == tmp_path / "test.png"
    assert ui == {"fg": 3, "saves": 1, "closed": []}
    ui["fg"] = 8
    assert viewer._image(3, row, tmp_path) is None
    assert ui["saves"] == 1
    ui["fg"] = 3
    viewer.details.clear()
    assert viewer._image(3, row, tmp_path) is None
    assert ui["saves"] == 1


def test_windows_default_export_requires_a_single_new_verified_wechat_file(tmp_path):
    import time
    from adapters.windows_wechat.managed import PictureSave
    root = tmp_path / "Pictures"
    root.mkdir()
    target = tmp_path / "private" / "image-1.jpg"
    target.parent.mkdir()
    stamp = time.strftime("%Y-%m-%d_%H%M%S")
    name = lambda n: root / f"微信图片_{stamp}_{n:03d}.jpg"
    old = name(100)
    old.write_bytes(FIRST)
    rec = ForwardRecord.parse(document())
    checks = rec.images["1.2.1"]
    save = PictureSave(root)
    assert not save.collect(target, checks)
    new = name(101)
    new.write_bytes(SECOND)
    assert not save.collect(target, checks)
    new.write_bytes(FIRST)
    assert save.collect(target, checks)
    assert target.read_bytes() == FIRST and old.read_bytes() == FIRST
    assert not new.exists()


def test_default_export_never_selects_between_two_new_files_or_follows_links(tmp_path):
    import time
    from adapters.windows_wechat.managed import PictureSave
    root = tmp_path / "Pictures"
    root.mkdir()
    dest = tmp_path / "received.jpg"
    other = tmp_path / "elsewhere.jpg"
    other.write_bytes(FIRST)
    checks = ForwardRecord.parse(document()).images["1.2.1"]
    ready = PictureSave(root)
    stamp = time.strftime("%Y-%m-%d_%H%M%S")
    a, b = (root / f"微信图片_{stamp}_{i}.jpg" for i in ("001", "002"))
    (root / "holiday.jpg").write_bytes(FIRST)
    assert not ready.collect(dest, checks)
    a.symlink_to(other)
    assert not ready.collect(dest, checks)
    a.unlink()
    a.write_bytes(FIRST)
    b.write_bytes(SECOND)
    assert not ready.collect(dest, checks)
    assert a.is_file() and b.is_file() and not dest.exists()
    b.unlink()
    dest.write_bytes(b"user data")
    assert not ready.collect(dest, checks)
    assert dest.read_bytes() == b"user data" and a.is_file() and other.is_file()


def test_reader_verifies_up_to_archive_boundary_and_keeps_original_positions(tmp_path):
    from adapters.windows_wechat.managed import RecordViewer, needs_record_images
    sources = {str(i): FIRST + bytes([i]) for i in range(1, 27)}
    raw = card(record(*(image_file(data) for data in sources.values())))
    event = payload(raw)
    attach_forward_images(event, Desktop(sources), encode, tmp_path)
    assert [a["recordPath"] for a in event["forwardImages"]] == list(sources)[:24]
    base = tmp_path / "record-a1b2c3d4"
    assert RecordViewer._abandoned(str(base / "image-24.jpg"), tmp_path)
    assert not RecordViewer._abandoned(str(base / "image-25.jpg"), tmp_path)
    mixed = card(record(*[say("文字")] * 5, image_file(FIRST), image_file(SECOND)))
    xml = "<msg><appmsg><type>57</type><title>看最后两张</title></appmsg></msg>"
    assert needs_record_images(dict(isGroup=True, mentioned=True, rawPayload=xml), mixed)


def test_reused_detail_rewinds_but_never_scrolls_after_focus_changes(monkeypatch):
    from types import SimpleNamespace
    from adapters.windows_wechat.managed import RecordViewer
    view = RecordViewer(None, None, "demo", True, None)
    marks = iter([100, 200, 200])
    pages = []
    monkeypatch.setattr(view, "_visible", lambda _: [
        SimpleNamespace(ClassName="text", Name="row", BoundingRectangle=SimpleNamespace(top=next(marks)))])
    monkeypatch.setattr(view, "_page", lambda h, p, direction, steps: pages.append((h, direction)) or True)
    monkeypatch.setattr(view, "_owns", lambda h: h == 2)
    assert view._rewind(2, None)
    assert not view._rewind(3, None)
    assert pages == [(2, 1), (2, 1)]


def test_plain_photo_uses_source_id_and_checks_the_original_bytes_before_resize(tmp_path):
    from adapters.windows_wechat.managed import PhotoSource
    data = FIRST
    md5 = hashlib.md5(data).hexdigest()
    xml = f'<msg><img md5="{md5}" length="{len(data)}" hdlength="0"/></msg>'
    target = dict(type="图片", local_id=7, shard="first", server_id=123, sort_seq=100)
    second = dict(target, server_id=124, local_id=8, sort_seq=101)
    scope = dict(conversationId="demo", serverMsgId="123")

    class Store:
        def get_message_row(self, room, local, shard):
            assert room == "demo" and local == 7 and shard == "first"
            return {"server_id": 123, "content": "sender:\n" + xml}

        def get_messages(self, room, limit):
            assert room == "demo"
            return [second, dict(type="文本", sort_seq=102), target]

    source = PhotoSource.resolve(Store(), scope, target, str)
    assert source.index == 1
    assert source.checks == ((len(data), md5),)
    file = tmp_path / "photo.jpg"
    file.write_bytes(SECOND)
    assert not source.matches(file)
    file.write_bytes(FIRST)
    assert source.matches(file)
    assert PhotoSource.resolve(Store(), dict(scope, serverMsgId="222"), target, str) is None
    assert PhotoSource.resolve(Store(), scope, dict(target, sort_seq=99), str) is None
    assert not PhotoSource.from_xml("<!DOCTYPE mock><msg><img/></msg>")
    assert not PhotoSource.from_xml('<msg><img length="123" md5="bad"/></msg>')


@pytest.mark.parametrize("case", ["matching", "wrong-bytes", "changed-chat", "not-visible", "active-user"])
def test_plain_photo_viewer_uses_exact_row_and_checked_export(monkeypatch, tmp_path, case):
    import sys
    import threading
    from types import SimpleNamespace
    from adapters.windows_wechat import managed
    from adapters.windows_wechat.managed import RecordViewer, PhotoSource

    source = PhotoSource(1, ((len(FIRST), hashlib.md5(FIRST).hexdigest()),))
    selected = []
    current = ["room"]
    cursor = []
    monkeypatch.setitem(sys.modules, "win32api", SimpleNamespace(SetCursorPos=cursor.append))
    monkeypatch.setitem(sys.modules, "win32gui", SimpleNamespace(GetCursorPos=lambda: (3, 5)))
    monkeypatch.setattr(managed, "idle_seconds", lambda: .5 if case == "active-user" else 2)
    ui = SimpleNamespace(ensure_window=lambda **kw: True, current_chat=lambda: current[0],
                         scroll_message_list_to_bottom=lambda **kw: None, _message_list=lambda: True)
    gui = SimpleNamespace(main_hwnd=1, _get_uia=lambda: ui)
    view = RecordViewer(gui, None, "room", True, threading.Event())
    first = SimpleNamespace(ClassName="mmui::ChatImageItemView", Name="图片")
    other = SimpleNamespace(ClassName="mmui::ChatBubbleReferItemView", Name="[图片]")
    unrelated = SimpleNamespace(ClassName="mmui::ChatTextItemView", Name="图片")

    def visible(panel):
        if case == "changed-chat":
            current[0] = "other"
        return [other] if case == "not-visible" else [first, unrelated, other]

    def save(window, row, folder):
        selected.append(row)
        path = folder / "image-1.jpg"
        path.write_bytes(SECOND if case == "wrong-bytes" else FIRST)
        return path

    monkeypatch.setattr(view, "_check_previews", lambda root: None)
    monkeypatch.setattr(view, "_owns", lambda window: window == 1)
    monkeypatch.setattr(view, "_visible", visible)
    monkeypatch.setattr(view, "_image", save)
    result = view.photo(source, tmp_path)
    if case == "matching":
        assert result and result.read_bytes() == FIRST and cursor == [(3, 5)]
    else:
        assert result is None
    assert selected == ([first] if case in ("matching", "wrong-bytes") else [])
    assert not view.details
