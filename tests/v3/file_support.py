"""Generate real, disposable office files. Only synthetic data is used."""
import io
import json
from dataclasses import replace
from hashlib import sha256

import pytest

from wechat_agent.v3.app import Message
from wechat_agent.v3.workbench.backend import MontyBackend

from .support import ALICE, ROOM

GRANTS = {"history.read", "links.read", "web.search", "files.read", "files.send", "sandbox.run", "charts.draw"}
ROWS = [["型号", "数量", "内价", "客户"], ["A17", 2, 90, "样本甲"], ["B24", 1, 120, "样本乙"]]


def ready(r, grants=GRANTS):
    r.app.native_read = replace(r.app.native_read, actions=True, image_in=True)
    r.app.set_skill(ROOM, "files", enabled=True)
    r.app.set_skill(ROOM, "sandbox", enabled=True)
    r.app.grant(ROOM, ALICE, grants)
    r.app.sandbox = MontyBackend.installed()
    return r


def xlsx(rows=ROWS):
    book = pytest.importorskip("openpyxl").Workbook()
    buf = io.BytesIO()
    for row in rows:
        book.active.append(row)
    book.save(buf)
    book.close()
    return buf.getvalue()


def docx(text="第一段\n第二段"):
    doc = pytest.importorskip("docx").Document()
    buf = io.BytesIO()
    for part in text.splitlines():
        doc.add_paragraph(part)
    doc.save(buf)
    return buf.getvalue()


def pdf():
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = pytest.importorskip("pypdf").PdfWriter()
    for i, color in enumerate(("1 0 0", "0 0 1"), 1):
        item = writer.add_blank_page(width=260, height=160)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        item[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        content = DecodedStreamObject()
        content.set_data(f"{color} rg 0 0 260 160 re f 0 g BT /F1 18 Tf 15 20 Td (Page {i}) Tj ET".encode())
        item[NameObject("/Contents")] = writer._add_object(content)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def ingest(r, *items, key="material", actor=ALICE, scope=ROOM):
    names = tuple("报价." + ext for ext, _ in items)
    assert r.app.receive(scope, Message(key, actor, "", r.now[0], kind="file", files=names)) is None
    tickets = r.app.files.tickets(scope, key)
    for ticket, (_, raw) in zip(tickets, items, strict=True):
        assert r.app.files.upload(scope, ticket["ticket"], raw, sha256(raw).hexdigest()) == "ready"
    return tickets


def info(r):
    return json.loads(r.model.calls[-1]["messages"][0]["content"])["files"]
