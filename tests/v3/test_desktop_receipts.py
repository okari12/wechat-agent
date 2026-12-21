"""Real adapter over an in-memory 4.x style list, detail row and UIA editor."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from adapters.windows_wechat.v3 import native
from adapters.windows_wechat.v3.desktop import Desktop
from adapters.windows_wechat.v3.messages import source_key
from evals.v3.desktop_fixture import ROOM, Chat, Window, row
from wechat_agent.v3.delivery.device import Confirmation, Payload

from .test_wechat_addressing import Editor, packet


@pytest.mark.parametrize(
    "fault",
    ["", "zstd", "late_body", "late_id", "old_id", "mismatch", "bytes", "wrong_slot"],
)
def test_confirm_long_text_from_native_detail_once(monkeypatch, caplog, fault):
    chat = Chat()
    win = Window(chat)
    desk = Desktop(
        chat,
        win,
        ROOM,
        chat.name,
        active=lambda _: True,
        gate=lambda: None,
        settle=lambda: None,
        timeout=1,
    )
    text = ("核实正文第一行。\n第二行有多段文字。\n" * 66) + "最后的结论。"
    clock = [10.0]
    monkeypatch.setattr(
        "adapters.windows_wechat.v3.desktop.time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            sleep=lambda t: clock.__setitem__(0, clock[0] + t),
        ),
    )
    chat.rows.append(
        row("旧内容", sender_username=ROOM.account, server_id=None, sort_seq=20)
    )
    win.on_sent = lambda r: chat.rows.append(
        dict(r, server_id=None, local_id=101, content=r["content"][:6])
    )
    reads = []

    def get_detail(peer, local_id, *, shard):
        assert peer == ROOM.peer
        reads.append(local_id)
        if local_id == 100:
            return dict(chat.rows[0], server_id="700")
        data = (ROOM.account + ":\r\n" + text.replace("\n", "\r\n") + "\r\n").encode()
        full = dict(chat.rows[1], server_id="701", content=data)
        if fault == "zstd":
            full["content"] = (
                pytest.importorskip("zstandard").ZstdCompressor().compress(data)
            )
        elif fault == "old_id":
            full["server_id"] = "700"
        elif fault == "wrong_slot":
            full["local_id"] = 103
        elif fault == "bytes":
            full["content"] = b"\xff"
        elif fault == "mismatch" or fault == "late_body" and reads.count(101) < 2:
            full["content"] = data.replace("结论".encode(), "错误".encode())
        elif fault == "late_id" and reads.count(101) < 2:
            full["server_id"] = 0
        return full

    chat.get_message_row = get_detail
    receipt = desk.submit(Payload(ROOM, "part", text, b""))
    assert win.count == 1 and reads[0] == 100
    if fault in ("", "zstd", "late_body", "late_id"):
        assert receipt == Confirmation(source_key("701"))
        assert reads.count(101) == (2 if fault.startswith("late") else 1)
    else:
        assert receipt is None
        assert (
            desk.receipt_code
            == {
                "wrong_slot": "native_id_pending",
                "mismatch": "text_mismatch",
                "old_id": "native_id_conflict",
                "bytes": "body_decode_failed",
            }[fault]
        )
        assert desk.receipt_code in caplog.text
        assert "核实正文" not in caplog.text and ROOM.account not in caplog.text


@pytest.mark.parametrize(
    "fault",
    ["", "draft", "title", "account", "focus", "swapped", "concurrent", "enter"],
)
def test_rollback_owns_the_field_and_exact_contents(monkeypatch, fault):
    ui = Editor(monkeypatch)
    keys = []

    def send(keys_in, waitTime):
        keys.append(keys_in)
        if keys_in == "{Ctrl}a":
            if fault == "concurrent":
                ui.edit += "人工输入"
        elif keys_in == "{Back}":
            ui.edit = ""
        else:
            raise RuntimeError("uncertain")

    def before():
        if fault == "draft":
            ui.edit += "人工输入"
        if fault == "swapped":
            ui._chat_input = lambda: Window(ui.chat)
        if fault == "account":
            ui.chat.account = "other"
        if fault == "title":
            ui.name = "其他群"
        if fault == "focus":
            ui.HasKeyboardFocus = False
        if fault == "enter":
            return ()
        raise RuntimeError("history interrupted")

    ui.SendKeys = send
    ui.desktop._before = before
    assert ui.desktop.submit(packet(mention=False)) is None
    if not fault:
        assert not ui.edit and keys == ["{Ctrl}a", "{Back}"]
    else:
        assert ui.edit == (
            "收到人工输入" if fault in ("draft", "concurrent") else "收到"
        )
        assert keys == {"concurrent": ["{Ctrl}a"], "enter": ["{Enter}"]}.get(fault, [])


def test_rollback_removes_only_our_lone_at(monkeypatch):
    ui = Editor(monkeypatch)
    ui.fault = "no_picker"
    original = ui.desktop.settle

    def interrupt():
        if ui.edit == "@":
            raise RuntimeError("picker failed")
        original()

    ui.desktop.settle = interrupt
    assert ui.desktop.submit(packet(quote=False)) is None
    assert not ui.edit and ui.actions[-1] == "{Back}" and "{Enter}" not in ui.actions


@pytest.mark.parametrize("flag", [None, "0", "1"])
def test_native_addressing_is_opt_in(monkeypatch, flag):
    import sys

    if flag is None:
        monkeypatch.delenv("WECHAT_V3_NATIVE_ADDRESSING", raising=False)
    else:
        monkeypatch.setenv("WECHAT_V3_NATIVE_ADDRESSING", flag)
    chat = Chat()
    monkeypatch.setitem(sys.modules, "win32gui", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "wechatauto", SimpleNamespace(rhythm=None))
    monkeypatch.setitem(
        sys.modules, "wechatauto.guia", SimpleNamespace(WeChatGUI=lambda: Window(chat))
    )
    assert native.create_desktop(chat, ROOM, chat.name).address_enabled is (flag == "1")
