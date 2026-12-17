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
