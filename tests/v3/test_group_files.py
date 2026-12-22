"""Group file ingestion through the application, gateway, local reader and scoped storage."""
from hashlib import sha256
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from wechat_agent.v3.app import Message
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.documents import formats

from .file_support import GRANTS, docx, info, ingest, pdf, ready, xlsx
from .native_support import attachment_choices, result, run, tools
from .support import ALICE, ROOM, deliver

pytest.importorskip("pypdf")
pytest.importorskip("defusedxml")
pytest.importorskip("pydantic_monty")


@pytest.mark.parametrize("name", ["../目录.txt", "/a.txt", "NUL.txt", "LPT1.txt", "a.zip", "a.csv.exe", "a.txt\x00", "", ".pdf"])
def test_no_path_or_unsupported_extension(name):
    with pytest.raises(Rejected):
        Message("x", ALICE, "", 100, kind="file", files=(name,))


@pytest.mark.parametrize(("ext", "raw"), [
    ("xlsx", lambda: xlsx([["col", *([None] * 65), "out of range"]])),
    ("xlsx", lambda: xlsx([["col"], *([[None]] * 1201), ["out of range"]])),
    ("xlsx", lambda: docx()), ("docx", lambda: xlsx()), ("pdf", lambda: b"%PDF-xxx\n%%EOF"),
    ("txt", lambda: b"PK\x03\x04\0"), ("csv", lambda: b"a,b\n1,2,3"),
    ("csv", lambda: b"code,quantity\n=1+1,4"), ("xlsx", lambda: xlsx([["a","b"],["x","=1+1"]])),
    ("txt", lambda: b"token=private-test-value"), ("txt", lambda: b"x" * (formats.MAX_BYTES+1)),
])
def test_invalid_and_unsafe_content_stays_outside_the_workspace(ext, raw):
    with pytest.raises(Rejected):
        formats.inspect(ext, raw())


def test_zip_limits_and_external_office_references():
    data = BytesIO()
    with ZipFile(BytesIO(xlsx())) as source, ZipFile(data, "w", ZIP_DEFLATED) as out:
        for item in source.infolist():
            body = source.read(item)
            if item.filename == "_rels/.rels":
                body = body.replace(b"<Relationship ", b'<Relationship TargetMode="External" ', 1)
            out.writestr(item, body)
    with pytest.raises(Rejected):
        formats.inspect("xlsx", data.getvalue())
    with ZipFile(data, "a", ZIP_DEFLATED) as out:
        out.writestr("huge.xml", b" " * (17 << 20))
    with pytest.raises(Rejected):
        formats.inspect("xlsx", data.getvalue())


def test_permission_before_ingest_and_atomic_batch_limit(trial, monkeypatch):
    r = ready(trial, GRANTS - {"files.read"})
    r.app.grant(ROOM, ALICE, set(), denied={"files.read"})
    r.app.receive(ROOM, Message("off", ALICE, "", r.now[0], kind="file", files=("a.txt",)))
    assert not r.app.files.tickets(ROOM, "off")
    r.app.grant(ROOM, ALICE, GRANTS, denied=set())
    with pytest.raises(Rejected):
        Message("large", ALICE, "", r.now[0], kind="file", files=("x.txt",)*5)
    monkeypatch.setattr(formats, "MAX_BATCH", 10)
    r.app.receive(ROOM, Message("two", ALICE, "", r.now[0], kind="file", files=("a.txt", "b.txt")))
    first, second = r.app.files.tickets(ROOM, "two")
    raw = b"123456"
    r.app.files.upload(ROOM, first["ticket"], raw, sha256(raw).hexdigest())
    with pytest.raises(Rejected, match="media_limit"):
        r.app.files.upload(ROOM, second["ticket"], raw, sha256(raw).hexdigest())


def test_second_sheet_dlp_and_metadata_are_not_a_data_preview():
    book = pytest.importorskip("openpyxl").Workbook()
    book.active.append(["型号"])
    second = book.create_sheet()
    second.append(["型号", "数量", "内价", "客户"])
    second.append(["A17", 2, 87, "测试丙"])
    buf = BytesIO()
    book.save(buf)
    book.close()
    doc = formats.inspect("xlsx", buf.getvalue())
    assert doc.project(None, "metadata") == {"format": "xlsx", "bytes": len(buf.getvalue()),
                                             "sheets": 2, "rows": [0, 1]}
    assert doc.project(None, "sheet:2")["data"] == [["A17", "2", "87", "测试丙"]]
    assert {"87", "测试丙"} <= doc.private() and "2" not in doc.private()
    with pytest.raises(Rejected, match="invalid_arguments"):
        doc.project(None, "sheet:3")


def test_pdf_export_preview_and_delivery(trial):
    pytest.importorskip("pypdfium2")
    from PIL import Image

    from wechat_agent.v3.workspace import assets

    ready(trial)
    ingest(trial, ("pdf", pdf()))

    def preview():
        call = trial.model.calls[-1]
        assert not attachment_choices(call)
        key, = result(call, "render")["asset_ids"]
        assert key != info(trial)[0]["asset_id"]
        return tools(("preview", "web_fetch", {"target": key}))

    def select():
        call = trial.model.calls[-1]
        key, = attachment_choices(call)
        assert call["messages"][-1]["content"][-1]["type"] == "image_url"
        return tools(("chosen", "attach", {"asset_ids": [key]}))

    def render():
        return tools(("render", "render_page", {"asset_id": info(trial)[0]["asset_id"], "page": 2}))

    trial.model.replies = [render, preview, select, ""]
    run(trial, "把第2页导成图，只发图", reply_to="material")
    packet = deliver(trial)
    assert packet.kind == "image" and not trial.web.calls and not trial.app.delivery.claim(ROOM, "desk")
    with Image.open(BytesIO(assets.load_image(trial.app.store.root, packet.asset))) as page:
        assert page.getpixel((100, 100))[:3] == (0, 0, 255)
