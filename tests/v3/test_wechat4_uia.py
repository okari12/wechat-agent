"""Sanitized 4.x UIA probe. No native handles, chats or credentials are needed."""

from __future__ import annotations

import sys

import pytest

from adapters.windows_wechat.v3 import locate, messages, records
from evals.v3.desktop_fixture import ROOM, row

from .test_wechat_addressing import Editor, node, packet


def element(role, kind, ident="", **kwargs):
    ctl = node(role, **kwargs)
    ctl.ControlTypeName, ctl.AutomationId = kind, ident
    return ctl


class WeChat4(Editor):
    def __init__(self, monkeypatch):
        super().__init__(monkeypatch)
        self.dismissals = []
        self.main = element("MainWindow", "WindowControl")
        self.main.GetChildren = lambda: (
            [node("ChatTextItemView")] * 150 + ([self.popup] if self.popup else [])
        )
        sys.modules["uiautomation"].GetRootControl().GetChildren = lambda: [self.main]
        win = sys.modules["win32gui"]
        win.WindowFromPoint = lambda _: (
            self.popup.NativeWindowHandle if self.popup else self.main_hwnd
        )
        win.PostMessage = self.post
        self.chat.rows = [row("[摘要]", server_id=None)]
        self.chat.get_message_row = self.detail

    def _message_list(self):
        return element(
            "RecyclerListView", "ListControl", children=self.visible, top=0, bottom=400
        )

    def detail(self, peer, local_id, *, shard):
        assert peer == ROOM.peer
        if local_id == 100:
            return row("alice:\r\n只在本群可见的原文".encode())
        return self.sent

    def post(self, handle, key, code, unused):
        self.dismissals.append((handle, key, code))
        self.dismiss()

    def right(self, x, y, *, waitTime):
        assert (x, y) == (80, 30)

        def choose(*, waitTime):
            self.actions.append("quote")
            self.quoted = "890"
            self.dismiss()

        items = [
            element(
                "XMenuView",
                "MenuItemControl",
                "XMenuItem." + name,
                name=name,
                click=choose,
            )
            for name in ("复制", "引用" if self.fault != "no_menu" else "转发", "多选")
        ]
        self.popup = element("XMenu", "WindowControl", hwnd=29, children=items)

    def SendKeys(self, keys, waitTime):
        if keys == "{Enter}":
            assert not self.popup
            self.count += 1
            body = self.edit
            if self.quoted:
                body = (
                    f"<msg><appmsg><title>{body}</title><type>57</type>"
                    "<refermsg><type>1</type><svrid>890</svrid><chatusr>alice</chatusr>"
                    "<displayname>甲</displayname></refermsg></appmsg></msg>"
                )
            kind = "文件/链接/卡片" if self.quoted else "文本"
            meta = (
                "<msgsource><atuserlist><![CDATA["
                + ",".join(self.at)
                + "]]></atuserlist></msgsource>"
            )
            codec = pytest.importorskip("zstandard").ZstdCompressor()
            self.sent = row(
                codec.compress(body.encode()),
                server_id=891,
                local_id=101,
                msgsource=None,
                source=meta.encode(),
                type=kind,
                sender_username=ROOM.account,
                sort_seq=1235,
            )
            self.chat.rows.append(
                dict(self.sent, content="[摘要]", server_id=None, source=None)
            )
            self.edit = ""
            return
        if keys != "{Shift}(2)":
            return super().SendKeys(keys, waitTime)
        self.edit += "@"

        def choose(*, waitTime):
            self.at.append("alice")
            self.edit += "甲\u2005"
            self.dismiss()

        cell = element("XTableCell", "ListItemControl", name="甲", click=choose)
        table = element(
            "XTableView",
            "ListControl",
            "chat_mention_view",
            children=[cell] * (2 if self.fault == "duplicate" else 1),
        )
        group = element(
            "ChatMentionList",
            "GroupControl",
            children=[table] * (2 if self.fault == "tables" else 1),
        )
        self.popup = element(
            "XPopover",
            "WindowControl",
            "MentionPopover",
            children=[] if self.fault == "empty" else [group],
            hwnd=27,
        )


@pytest.mark.parametrize(
    "fault", ["", "duplicate", "no_menu", "wrong_hit", "tables", "empty"]
)
def test_independent_child_window_and_raw_record(monkeypatch, fault):
    ui = WeChat4(monkeypatch)
    ui.fault = fault
    if fault == "wrong_hit":
        sys.modules["win32gui"].WindowFromPoint = lambda _: 17
    proof = ui.desktop.submit(packet())
    assert ui.count == 1 and proof and not ui.edit and not ui.popup
    assert (proof.address["quote"] == "quoted") == (
        fault not in ("no_menu", "wrong_hit")
    )
    if fault in ("duplicate", "wrong_hit", "tables", "empty"):
        assert ui.at == [] and ui.actions.count("{Back}") == 1
        assert (27, 1, 27) in ui.dismissals and (27, 2, 27) in ui.dismissals
    else:
        assert ui.at == ["alice"] and set(proof.address["members"].values()) == {
            "entity"
        }
    if fault in ("no_menu", "wrong_hit"):
        assert (29, 1, 27) in ui.dismissals
    assert all(handle != 17 for handle, _, _ in ui.dismissals)


@pytest.mark.parametrize("bad", ["sender", "peer", "id", "slot"])
def test_wrong_source_never_opens_menu(monkeypatch, bad):
    ui = WeChat4(monkeypatch)
    old = ui.chat.get_message_row
    change = {
        "sender": {"sender_username": "bob"},
        "peer": {"talker": "other"},
        "id": {"server_id": 892},
        "slot": {"local_id": 101},
    }[bad]
    ui.chat.get_message_row = lambda *a, **kw: dict(old(*a, **kw), **change)
    expected = packet().address["reply"]
    assert not locate.visible(
        ui.desktop, expected["source"], sender=expected["sender"]
    )[0]
    assert ui.quoted == "" and ui.count == 0


def test_inbound_compressed_card_uses_original_author_and_source(monkeypatch):
    ui = WeChat4(monkeypatch)
    raw = "<appmsg><title>展开下</title><type>57</type><refermsg><svrid>890</svrid></refermsg></appmsg>"
    data = pytest.importorskip("zstandard").ZstdCompressor().compress(raw.encode())
    brief = row("[引用]", type="文件/链接/卡片", server_id=None)
    ui.chat.get_message_row = lambda *a, **kw: dict(
        brief,
        server_id=777,
        content=data,
        msgsource=None,
        source=f"<atuserlist><![CDATA[{ROOM.account}]]></atuserlist>",
    )
    msg = messages.decode(
        ROOM,
        records.expand(ui.chat, ROOM, brief),
        messages.Directory({}),
        resolve=lambda k: "item" if k == messages.source_key("890") else "",
    )
    assert (msg.text, msg.reply_to, msg.actor, msg.addressed) == (
        "展开下",
        "item",
        "alice",
        True,
    )
