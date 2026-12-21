"""Synthetic native cards -> signed upload -> workspace, and verified native file sends."""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from hashlib import md5, sha256
from pathlib import Path

import pytest

from adapters.windows_wechat.v3 import documents
from adapters.windows_wechat.v3.capture import Capture, _verified
from adapters.windows_wechat.v3.inbound import Inbox, origin
from adapters.windows_wechat.v3.messages import row_key
from evals.v3.desktop_fixture import ROOM, row
from wechat_agent.v3.app import Message
from wechat_agent.v3.delivery.device import Confirmation, Device, Payload

from .file_support import GRANTS, docx, info, pdf, xlsx
from .http_support import running_gateway
from .native_support import result, tools
from .test_wechat_addressing import Editor, node

SAMPLES = [("pdf", pdf), ("xlsx", xlsx), ("docx", docx),
           ("csv", lambda: b"col,count\na,4"), ("txt", lambda: b"line one\nline two")]


def native_card(raw, name):
    checksum = md5(raw, usedforsecurity=False).hexdigest()
    return (f"<msg><appmsg><title>{name}</title><type>6</type>"
            f"<appattach><fileext>{name.split('.')[-1]}</fileext><totallen>{len(raw)}</totallen>"
            f"<md5>{checksum}</md5></appattach></appmsg></msg>")


def fixture(ui, folder, raw, ext, created, *, fault=""):
    name = "真实附件." + ext
    item = row("[文件]", type="文件/链接/卡片", create_time=created)
    full = dict(item, content=native_card(raw, name))
    ui.chat.rows = [item, row("前面消息甲", sort_seq=1233, server_id="879", local_id=98),
                    row("前面消息乙", sort_seq=1232, server_id="878", local_id=97)]
    ui.chat.account_dir = folder
    ui.chat.get_message_row = lambda *_a, **_kw: full
    month = datetime.fromtimestamp(created, timezone(timedelta(hours=8))).strftime("%Y-%m")
    location = folder / "msg" / "file" / month / ("真实附件(1)." + ext)
    hits = []

    def click(**kw):
        hits.append(1)
        if fault == "timeout":
            return
        location.parent.mkdir(parents=True)
        location.write_bytes(b"X" * len(raw) if fault == "wrong_bytes" else raw)
        if fault == "replaced":
            full["server_id"] = "999"

    button = node("ButtonControl", "打开" if fault == "open" else "下载", click=click, top=120, bottom=150)
    target = node("ChatFileItemView", name, top=115, bottom=175, children=[button])
    ui.visible = [node("ChatTextItemView", "前面消息乙"),
                  node("ChatTextItemView", "前面消息甲", top=60, bottom=100), target]
    if fault == "ambiguous":
        ui.visible.pop(0)
    if fault == "cross":
        full["sender_username"] = "different"
    return item, full, hits


@pytest.mark.parametrize(("ext", "make"), SAMPLES)
def test_scoped_download_from_abbreviated_card_to_real_workspace(trial, tmp_path, monkeypatch, ext, make):
    ui = Editor(monkeypatch)
    ui.chat.rows = []
    trial.app.configure(ROOM, enabled=True)
    trial.app.set_skill(ROOM, "files", enabled=True)
    trial.app.grant(ROOM, "alice", GRANTS)
    raw = make()
    with running_gateway(trial.app, scope=ROOM) as http, Device(tmp_path / "wx", http, ROOM, "desk") as device:
        reader = Inbox(device, ui.chat)
        assert reader.scan() == 0
        item, _, hits = fixture(ui, tmp_path, raw, ext, trial.now[0] // 1000)
        assert reader.scan() == 3 and device.upload() == 3
        assert device.files_pending() == 1
        capture = Capture(ui.chat, ROOM, tmp_path / "stage",
                          verify=lambda source, row: origin(device, source, row),
                          download=lambda *a: documents.download(ui.desktop, threading.Event(), *a))
        device.upload_files(capture)
        assert hits == [1] and not device.files_pending()
        assert not trial.app.files.tickets(ROOM, row_key(item))
        assert not ui.count

    def read():
        meta, = info(trial)
        assert meta["format"] == ext and "真实附件" not in str(trial.model.calls)
        return tools(("view", "web_fetch", {"target": meta["asset_id"], "focus": "metadata"}))

    trial.model.replies = [read, "读取完毕"]
    trial.app.receive(ROOM, Message("ask", "alice", "仅读取这个文件，不联网",
                                   trial.now[0], True, reply_to=row_key(item)))
    assert trial.app.work_one()
    answer = result(trial.model.calls[-1], "view")
    assert answer["safe_code"] == "ok" and answer["local"] and not trial.web.calls


@pytest.mark.parametrize("fault", ["timeout", "wrong_bytes", "replaced", "open", "ambiguous", "cross", "stopped"])
def test_never_open_a_file_or_pick_an_adjacent_card(monkeypatch, tmp_path, fault):
    ui = Editor(monkeypatch)
    item, full, hits = fixture(ui, tmp_path, b"one", "txt", 1797580800, fault=fault)
    stop = threading.Event()
    if fault == "stopped":
        stop.set()
    assert not documents.download(ui.desktop, stop, row_key(item), item, dict(full), _verified, timeout=.01)
    assert hits == ([1] if fault in ("timeout", "replaced", "wrong_bytes") else [])
    assert ui.count == 0


@pytest.mark.parametrize(("ext", "make"), SAMPLES)
def test_native_full_row_confirms_all_output_types(tmp_path, monkeypatch, ext, make):
    ui = Editor(monkeypatch)
    desktop = ui.desktop
    desktop.file_enabled = True
    raw = make()
    path = tmp_path / ("output." + ext)
    path.write_bytes(raw)
    payload = Payload(ROOM, "one", "", b"", document=path, document_sha256=sha256(raw).hexdigest())
    calls = []

    def send(filename, *, who, verify):
        calls.append(filename)
        assert who is None and not verify and Path(filename).read_bytes() == raw
        abbreviated = row("[文件]", type="文件", sender_username=ROOM.account, server_id="891", sort_seq=1238)
        ui.chat.rows.append(abbreviated)
        ui.chat.get_message_row = lambda *_a, **_kw: dict(abbreviated, content=native_card(raw, path.name))
        return {"status": "success"}

    ui.send_file = send
    assert isinstance(desktop.submit(payload), Confirmation)
    assert calls == [str(path)]


@pytest.mark.parametrize("ext", ["pdf", "xlsx", "docx", "csv", "txt"])
def test_file_transport_rejects_mislabelled_bytes(tmp_path, monkeypatch, ext):
    ui = Editor(monkeypatch)
    ui.desktop.file_enabled = True
    raw = b"MZ\x00fake"
    path = tmp_path / ("output." + ext)
    path.write_bytes(raw)
    payload = Payload(ROOM, "one", "", b"", document=path, document_sha256=sha256(raw).hexdigest())
    ui.send_file = lambda *_a, **_kw: pytest.fail("not a document")
    assert ui.desktop.submit(payload) is None
