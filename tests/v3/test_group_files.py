"""Group file ingestion through the application, gateway, local reader and scoped storage."""
from hashlib import sha256
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from wechat_agent.v3.app import Message, Scope
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.delivery.device import Device
from wechat_agent.v3.documents import formats, library

from .file_support import GRANTS, docx, info, ingest, pdf, ready, xlsx
from .http_support import running_gateway
from .native_support import attachment_choices, names, result, run, tools
from .support import ALICE, ROOM, deliver

pytest.importorskip("pypdf")
pytest.importorskip("defusedxml")
pytest.importorskip("pydantic_monty")


@pytest.mark.parametrize(("ext", "make", "slice_", "expected"), [
    ("xlsx", xlsx, [1, 2], "样本乙"),
    ("csv", lambda: "型号,单价\nA17,90\nB24,120".encode(), [0, 1], "A17"),
    ("txt", lambda: "第一行\n第二行".encode(), [4, 7], "第二行"),
    ("txt", lambda: ("x" * 18000 + "后文").encode(), [18000, 18002], "后文"),
    ("docx", docx, [4, 7], "第二段"),
    ("pdf", pdf, [1, 2], "Page 2"),
])
def test_real_group_documents_are_local_read_only(trial, ext, make, slice_, expected):
    r = ready(trial)
    ingest(r, (ext, make()))

    def read():
        meta, = info(r)
        assert set(meta) >= {"format", "asset_id", "bytes"} and meta["format"] == ext
        assert len(meta["asset_id"]) == 32 and "报价." not in str(r.model.calls)
        assert "web_fetch" in names(r.model.calls[-1])
        assert not attachment_choices(r.model.calls[-1])
        assert not names(r.model.calls[-1]) & {"schedule", "memory"}
        return tools(("view", "web_fetch", {"target": meta["asset_id"], "range": slice_}))

    r.model.replies = [read, "已核对这段内容。"]
    run(r, "读取附件内容，禁止联网", reply_to="material")
    item = result(r.model.calls[1], "view")
    assert item["local"] and item["safe_code"] == "ok" and expected in str(item["data"])
    if ext in ("xlsx", "csv"):
        assert item["data"]["header"][0] == "型号" and len(item["data"]["data"]) == 1
    if ext == "pdf":
        assert item["data"]["pages"] == 2 and "Page 1" not in item["data"]["text"]
    assert deliver(r).kind == "text" and not r.web.calls


def test_upload_and_native_transfer_do_not_store_original_file_names(trial, tmp_path):
    r = ready(trial)
    samples = (b"city,people\nA,3", b"plain text")
    with running_gateway(r.app) as http, Device(tmp_path/"device", http, ROOM, "desk") as device:
        msg = Message("up", ALICE, "", r.now[0], kind="file", files=("private-name.csv", "private.txt"))
        device.stage(msg)
        assert "private" not in device.db.execute("SELECT payload FROM uploads").fetchone()[0]
        assert device.upload() == 1
        assert len(r.app.files.tickets(ROOM, "up")) == 2

        def export(key, parts):
            assert key == "up" and parts == ("1", "2")
            return dict(zip(parts, samples, strict=True))

        device.upload_files(export)
        device.upload_files(lambda *_: pytest.fail("duplicate export"))
        assert not r.app.files.tickets(ROOM, "up")
    r.model.replies = ["两份文件。"]
    run(r, "看看我刚才发的附件")
    assert [v["format"] for v in info(r)] == ["csv", "txt"]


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


def test_ticket_hash_scope_expiry_and_revocation(trial):
    r = ready(trial)
    other = Scope(ROOM.account, "group", "b")
    r.app.configure(other, enabled=True)
    r.app.receive(ROOM, Message("new", ALICE, "", r.now[0], kind="file", files=("notes.txt",)))
    ticket = r.app.files.tickets(ROOM, "new")[0]["ticket"]
    raw = b"hello"
    checksum = sha256(raw).hexdigest()
    with pytest.raises(Rejected, match="invalid_ticket"):
        r.app.files.upload(other, ticket, raw, checksum)
    with pytest.raises(Rejected, match="invalid_media"):
        r.app.files.upload(ROOM, ticket, b"wrong", checksum)
    for _ in range(2):
        assert r.app.files.upload(ROOM, ticket, raw, checksum) == "ready"
    with pytest.raises(Rejected, match="media_conflict"):
        r.app.files.upload(ROOM, ticket, b"new", sha256(b"new").hexdigest())
    r.app.grant(ROOM, ALICE, GRANTS - {"files.read"}, denied={"files.read"})
    r.app.grant(ROOM, ALICE, GRANTS, denied=set())
    with pytest.raises(Rejected, match="invalid_ticket"):
        r.app.files.upload(ROOM, ticket, raw, checksum)
    r.app.receive(ROOM, Message("late", ALICE, "", r.now[0], kind="file", files=("file.txt",)))
    ticket = r.app.files.tickets(ROOM, "late")[0]["ticket"]
    r.now[0] += library.UPLOAD_MS
    with pytest.raises(Rejected, match="invalid_ticket"):
        r.app.files.upload(ROOM, ticket, raw, checksum)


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


@pytest.mark.parametrize("finish", ["ready", "expired", "unavailable"])
def test_immediate_followup_waits_for_upload_without_a_model_call(trial, finish):
    from .native_support import receive

    r = ready(trial)
    r.app.receive(ROOM, Message("file", ALICE, "", r.now[0], kind="file", files=("x.csv",)))
    ticket = r.app.files.tickets(ROOM, "file")[0]["ticket"]
    rid = receive(r, "分析这份表", reply_to="file")
    assert r.app.work_one() == rid and not r.model.calls
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "waiting_media"
    assert r.app.work_one() is None
    if finish == "expired":
        r.now[0] += 15_000
    elif finish == "unavailable":
        assert r.app.files.unavailable(ROOM, ticket) == "unavailable"
    else:
        raw = b"x,y\n1,2"
        r.app.files.upload(ROOM,ticket,raw,sha256(raw).hexdigest())
        r.model.replies = ["有一行数据。"]
    assert r.app.work_one() == rid
    if finish == "ready":
        assert info(r)[0]["rows"] == [1]
    else:
        assert not r.model.calls and r.app.status(ROOM, ALICE, rid)["reason"] == "media_unavailable"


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
