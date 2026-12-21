"""Synthetic device records only. No desktop SDK, live WeChat or account directory."""
from hashlib import md5, sha256
from pathlib import Path

import pytest

from adapters.windows_wechat.v3 import documents
from adapters.windows_wechat.v3.capture import Capture
from adapters.windows_wechat.v3.desktop import Desktop
from adapters.windows_wechat.v3.messages import Directory, decode
from evals.v3.desktop_fixture import ROOM, Chat, Window, row
from wechat_agent.v3.delivery.device import Confirmation, Payload

RAW = b"city,items\nShanghai,2\n"
TYPE = "文件/链接/卡片"


def xml(name="sheet.csv", data=RAW):
    checksum = md5(data, usedforsecurity=False).hexdigest()
    return (f"<msg><appmsg><type>6</type><title>{name}</title><md5>{checksum}</md5>"
            f"<appattach><totallen>{len(data)}</totallen><fileext>csv</fileext></appattach></appmsg></msg>")


@pytest.mark.parametrize("name", ["../file.csv", "x.xlsx", "subdir/file.csv", "D:\\tmp.csv", ".csv"])
def test_malformed_file_card(name):
    assert documents.card(xml(name)) is None


def test_capture_requires_original_row_checksum_and_regular_file(tmp_path):
    chat = Chat()
    chat.account_dir = tmp_path
    path = tmp_path / "msg/file/2026-12/sheet.csv"
    path.parent.mkdir(parents=True)
    path.write_bytes(RAW)
    event = row(xml(), type=TYPE)
    chat.rows = [event]
    chat.get_message_row = lambda *a, **kw: event
    msg = decode(ROOM, event, Directory({}))
    assert (msg.kind, msg.files) == ("file", ("1.csv",))
    assert decode(ROOM, row(xml()), Directory({})).kind == "text"
    read = Capture(chat, ROOM, tmp_path / "unused", verify=lambda s, r: s == msg.key)
    assert read(msg.key, ("1",)) == {"1": RAW}
    assert not Capture(chat, ROOM, tmp_path / "unused")(msg.key, ("1",))
    chat.get_message_row = lambda *a, **kw: dict(event, sender_username="unrelated")
    assert not read(msg.key, ("1",))
    chat.get_message_row = lambda *a, **kw: event
    path.write_bytes(RAW.replace(b"2", b"4"))
    assert not read(msg.key, ("1",))
    path.unlink()
    original = tmp_path / "outside.csv"
    original.write_bytes(RAW)
    path.symlink_to(original)
    assert not read(msg.key, ("1",))


@pytest.mark.parametrize("valid", [True, False])
def test_document_confirmation_must_match_submitted_bytes(tmp_path, valid):
    chat = Chat()
    window = Window(chat)
    desktop = Desktop(chat, window, ROOM, chat.name, active=lambda hwnd: True,
                      gate=lambda: None, settle=lambda: None, timeout=0)
    path = tmp_path / "output.csv"
    path.write_bytes(RAW)
    payload = Payload(ROOM, "one", "", b"", document=path, document_sha256=sha256(RAW).hexdigest())

    def send(filename, **kwargs):
        assert Path(filename) == path
        content = xml(path.name, RAW if valid else RAW.replace(b"2", b"5"))
        chat.rows.append(row(content, sender_username=ROOM.account, server_id="901", sort_seq=1400, type=TYPE))
        return {"status": "success"}

    window.send_file = send
    assert desktop.submit(payload) is None and not chat.rows
    desktop.file_enabled = True
    assert isinstance(desktop.submit(payload), Confirmation) is valid
    assert len(chat.rows) == 1
