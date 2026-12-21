"""Single-use document decoder. Run as an isolated interpreter, never execute a document."""
from __future__ import annotations

import csv
import io
import json
import logging
import sys
import zipfile

MAX_TEXT = 180_000
MAX_ROWS = 1200
MAX_CELLS = 18_000
MAX_INFLATED = 16 << 20
MAX_PAGES = 80


def check(ok):
    if not ok:
        raise ValueError("invalid_document")


def clean(value):
    text = "" if value is None else str(value)
    check(all(ch.isprintable() or ch in "\n\t\r\u00a0\u3000" for ch in text))
    return text


def table(rows):
    data = []
    for row in rows:
        check(len(data) < MAX_ROWS and 1 <= len(row) <= 64)
        cells = [clean(c) for c in row]
        check(all(len(v) <= 2048 for v in cells))
        for value in cells:
            # Do not let a formula become active when opened by a spreadsheet client.
            s = value.strip()
            if s.startswith(("=", "@", "+", "-")):
                check(s[0] in "+-" and s[1:].replace(".", "", 1).isdigit())
        data.append(cells)
    check(data and any(data[0]) and len(data) * len(data[0]) <= MAX_CELLS)
    check(all(len(row) == len(data[0]) for row in data))
    return data


def office(ext, raw):
    from defusedxml import ElementTree as xml

    check(raw.startswith(b"PK\x03\x04") and raw.endswith(b"\x00\x00"))
    main = {"xlsx": "xl/workbook.xml", "docx": "word/document.xml"}[ext]
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        infos = z.infolist()
        check(len(infos) <= 384 and main in z.namelist() and "_rels/.rels" in z.namelist())
        check(not z.comment and sum(i.file_size for i in infos) <= MAX_INFLATED)
        seen = set()
        for i in infos:
            name = i.filename.casefold()
            check(not i.flag_bits & 1 and i.compress_type in (0, 8))
            check(name not in seen and "\\" not in name and ":" not in name and
                  not name.startswith("/") and ".." not in name.split("/") and len(name) <= 256)
            seen.add(name)
            check(not any(x in name for x in ("embeddings/", "activex/", "externallinks/", "vbaproject", "connections.")))
            check(i.file_size <= 6 << 20 and (i.external_attr >> 28) != 10)
            if i.is_dir():
                continue
            check(name.endswith((".xml", ".rels", ".png", ".jpeg", ".jpg")))
            data = z.read(i)
            if name.endswith((".xml", ".rels")):
                root = xml.fromstring(data, forbid_dtd=True)
                for el in root.iter():
                    tag = el.tag.split("}")[-1]
                    check(tag not in ("altChunk", "oleObject", "instrText", "fldSimple", "externalReference"))
                    if tag == "Relationship":
                        check(el.get("TargetMode", "").lower() != "external")
                        check(":" not in el.get("Target", "") and not el.get("Target", "").startswith("//"))
                    if name.startswith("xl/worksheets/"):
                        check(tag != "f")
                        if tag in ("row", "c"):
                            coord = el.get("r", "")
                            col = coord.rstrip("0123456789")
                            if tag == "c":
                                check(col.isascii() and col.isalpha() and col.isupper()
                                      and (len(col) == 1 or len(col) == 2 and col <= "BL"))
                            else:
                                check(not col)
                            check(1 <= int(coord[len(col):]) <= MAX_ROWS)
                    if tag == "Override":
                        check("macroenabled" not in el.get("ContentType", "").lower())
                if i.filename == main:
                    document = root
        check("[content_types].xml" in seen)
    if ext == "docx":
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        check(document.tag == ns + "document")
        parts = ["".join(clean(t.text) for t in p.iter(ns + "t")) for p in document.iter(ns + "p")]
        check(len(parts) <= 4096)
        return {"parts": parts}
    from openpyxl import load_workbook

    book = load_workbook(io.BytesIO(raw), read_only=True, data_only=False, keep_links=False)
    try:
        check(1 <= len(book.worksheets) <= 8)
        sheets = []
        for ws in book.worksheets:
            # Ignore cached dimensions. They can hide cells from the privacy projection.
            ws.reset_dimensions()
            rows = list(ws.iter_rows(min_row=1, max_row=MAX_ROWS+1, max_col=65, values_only=True))
            while rows and all(c is None for c in rows[-1]):
                rows.pop()
            width = max((i for row in rows for i, c in enumerate(row, 1) if c is not None), default=0)
            check(0 < width <= 64 and ws.sheet_state == "visible")
            sheets.append(table(row[:width] for row in rows))
        return {"sheets": sheets}
    finally:
        book.close()


def pdf(raw):
    from pypdf import PdfReader

    check(raw.startswith(b"%PDF-") and raw.rstrip().endswith(b"%%EOF"))
    reader = PdfReader(io.BytesIO(raw), strict=True)
    check(not reader.is_encrypted and 0 < len(reader.pages) <= MAX_PAGES)
    # Reject interactive documents, active actions and attachments, even in object streams.
    forbidden = {"/OpenAction", "/AA", "/JS", "/JavaScript", "/EmbeddedFiles", "/EF", "/AcroForm",
                 "/RichMedia", "/XFA", "/Launch", "/SubmitForm", "/ImportData", "/URI", "/GoToR"}
    pending = [reader.root_object]
    visited = set()
    while pending:
        obj = pending.pop()
        if hasattr(obj, "get_object"):
            obj = obj.get_object()
        if not isinstance(obj, (dict, list)) or id(obj) in visited:
            continue
        visited.add(id(obj))
        check(len(visited) <= 12000)
        if isinstance(obj, dict):
            check(not forbidden.intersection(obj) and str(obj.get("/S", "")) not in forbidden)
            pending.extend(obj.values())
        else:
            pending.extend(obj)
    return {"parts": [clean(p.extract_text()) for p in reader.pages]}


def decode(ext, raw):
    if ext == "pdf":
        return pdf(raw)
    if ext in {"docx", "xlsx"}:
        return office(ext, raw)
    text = clean(raw.decode("utf-8-sig"))
    check(ext in {"txt", "csv"} and len(text) <= MAX_TEXT and text.strip())
    check(not text.startswith(("%PDF-", "MZ\x90")) and not text.lstrip().lower().startswith(("<html", "<script", "<!doctype")))
    if ext == "txt":
        return {"parts": [text]}
    rows = table(csv.reader(io.StringIO(text, newline=""), strict=True))
    check(len(rows[0]) >= 2)
    return {"sheets": [rows]}


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        if sys.platform != "win32":
            import resource

            resource.setrlimit(resource.RLIMIT_CPU, (5, 6))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            if sys.platform == "linux":
                resource.setrlimit(resource.RLIMIT_AS, (384 << 20, 384 << 20))
        result = decode(sys.argv[1], sys.stdin.buffer.read(4 << 20))
        output = json.dumps(result, ensure_ascii=False).encode()
        check(len(output) <= 768 << 10)
        sys.stdout.buffer.write(output)
    except ImportError:
        sys.exit(4)
    except Exception:  # noqa: BLE001 - malformed documents only produce a fixed process exit status
        sys.exit(2)
