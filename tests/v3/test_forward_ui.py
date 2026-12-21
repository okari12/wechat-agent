"""Exercise the real multi-select driver against a synthesized accessible desktop and DB."""

import sys
from hashlib import sha256
from types import SimpleNamespace

import pytest
from PIL import Image, ImageGrab

from adapters.windows_wechat.v3.controls import NativeControls
from adapters.windows_wechat.v3.desktop import Desktop
from adapters.windows_wechat.v3.staging import HELPER
from wechat_agent.v3.contracts import native_media
from wechat_agent.v3.delivery.device import Payload

from .support import ROOM
from .test_forward_staging import Client, card
from .test_media import picture
from .test_wechat4_uia import element


class ForwardWindow(Client):
    pid = 300

    def __init__(self, patches, fault, payload):
        super().__init__()
        self.fault = fault
        self.offset = 0
        self.payload = payload
        self.title = ""
        self.selected = set()
        self.sent = []
        self.popup = None
        self._win = element("MainWindow", "WindowControl")
        self._win.GetChildren = lambda: [self.popup] if self.popup else []
        self.toolbar = element("MultiSelectToolBar", "ToolBarControl")
        self.button = element(
            "XButton", "ButtonControl", name="合并转发", top=400, bottom=430
        )
        self.picker = element("Picker", "WindowControl", hwnd=55)
        self.fg = 17
        self.missed = []

        def find(root, predicate, max_depth):
            for n in (self.toolbar, self.button):
                if predicate(n):
                    return n
            return None

        ops = SimpleNamespace(
            _wait_window=self.picker_window,
            select_one=self.select_one,
            send=self.send,
            close_dialog=self.close,
        )
        patches.setitem(
            sys.modules,
            "wechatauto",
            SimpleNamespace(uia_driver=SimpleNamespace(_find_by=find)),
        )
        patches.setitem(
            sys.modules,
            "wechatauto.forward",
            SimpleNamespace(FWD_TITLE="发送给", ForwardOps=lambda **kw: ops),
        )
        patches.setitem(
            sys.modules,
            "uiautomation",
            SimpleNamespace(
                GetRootControl=lambda: SimpleNamespace(GetChildren=lambda: [self._win]),
                RightClick=self.menu,
            ),
        )
        patches.setitem(
            sys.modules,
            "win32gui",
            SimpleNamespace(
                GetAncestor=lambda h, _: h,
                GetWindow=lambda *_: 17,
                GetForegroundWindow=lambda: self.fg,
                WindowFromPoint=lambda pos: 29 if self.popup else 17,
            ),
        )
        patches.setattr(ImageGrab, "grab", self.grab)
        self.chat.write("filehelper", "文本", "和此转发无关")

    def picker_window(self, title):
        assert title == "发送给"
        self.fg = 55
        return self.fg, self.picker

    def close(self):
        self.fg = 17

    def select_one(self, name):
        self.title = name
        if self.fault == "late":
            self.chat.write("filehelper", "图片")
        if self.fault == "wrong_picker":
            self.fg = 2
        if self.fault == "wrong_group":
            return {"ok": True, "username": "another@chatroom"}
        if self.fault == "wrong_title":
            return {"ok": True, "name": "演练群同名联系人"}
        return {"ok": self.fault != "picker"}

    def send(self, expect):
        self.sent.append((expect, self.title))
        self.close()
        self.chat.write(ROOM.peer, "聊天记录", card(self.payload))
        return {"ok": self.fault != "unknown"}

    def scroll_message_list_to_bottom(self):
        self.offset = 0

    def _set_cursor(self, *point):
        self.cursor = point

    def _mouse_wheel(self, d):
        assert d == 120
        self.offset += 2 if self.fault != "jump" else 4

    def _message_list(self, win):
        rows = []
        for i, kind in enumerate(
            self.payload.order[::-1][self.offset : self.offset + 3]
        ):
            cls, label = {
                "image": ("ChatImageItemView", "图片"),
                "video": ("ChatVideoItemView", "视频"),
                "text": ("ChatBubbleItemView", self.payload.text),
            }[kind]
            if self.fault == "text" and kind == "text":
                label = "别人的消息"
            y = 220 - 100 * i
            rows.append(
                element(cls, "ListItemControl", name=label, top=y, bottom=y + 85)
            )
        return element(
            "RecyclerListView", "ListControl", children=rows, top=0, bottom=360
        )

    def _row_content_point(self, box):
        return 180, box.top + 42

    def grab(self, bbox, all_screens):
        row = self.offset + round((222 - bbox[1]) / 100)
        return Image.new(
            "RGB", (40, 60), "#09e080" if row in self.selected else "white"
        )

    def menu(self, x, y, *, waitTime):
        def pick(*, waitTime):
            self.selected = {0} if self.fault != "wrong_check" else {1}
            self.popup = None

        item = element(
            "XMenuView", "MenuItemControl", "XMenuItem.04", name="多选", click=pick
        )
        self.popup = element("XMenu", "WindowControl", hwnd=29, children=[item])

    def _click_at(self, x, y):
        if y == 415:
            assert self.selected == set(range(len(self.payload.order)))
            return
        i = self.offset + round((246 - y) / 100)
        if i in self.selected:
            self.missed.append(i)
        if self.fault != "unchecked":
            self.selected.add(i)


@pytest.mark.parametrize(
    "fault",
    [
        "",
        "late",
        "text",
        "wrong_check",
        "unchecked",
        "jump",
        "picker",
        "wrong_picker",
        "wrong_group",
        "wrong_title",
        "unknown",
    ],
)
def test_exact_selection_across_screens_and_one_forward_click(
    tmp_path, monkeypatch, fault
):
    path = tmp_path / "clip.mp4"
    data = b"\x00\x00\x00\x18ftypisom" + b"x" * 28
    path.write_bytes(data)
    pics = tuple(picture((i, 21, 19)) for i in range(12))
    order = ("text", *["image"] * len(pics), "video")
    payload = Payload(
        ROOM,
        "bound",
        "标题和摘要\n不混入历史消息",
        b"",
        originals=pics,
        video=path,
        video_sha256=sha256(data).hexdigest(),
        order=order,
        staging_guard=lambda: True,
    )
    ui = ForwardWindow(monkeypatch, fault, payload)
    desk = Desktop(
        ui.chat,
        ui,
        ROOM,
        ui.chat.name,
        active=lambda _: ui.fg == 17,
        gate=lambda: None,
        settle=lambda: None,
        timeout=0,
        controls=NativeControls(),
    )
    desk.original_enabled = desk.video_enabled = True
    desk.staging_chat = HELPER
    proof = desk.submit(payload)
    assert not ui.missed
    assert ui.sent == ([(1, ui.chat.name)] if fault in ("", "unknown") else [])
    if fault:
        assert proof is None
    else:
        assert proof and proof.native == native_media(order) and ui.offset >= 10
        assert ui.peer == ROOM.peer and ui.opened[-1] == (ui.chat.name, "群聊")
