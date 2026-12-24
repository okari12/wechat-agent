"""Locate and attach inbound/quoted local WeChat document files (PDF, DOCX, plain text)."""

from __future__ import annotations

import base64
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path

INBOUND_DOC_EXTS = frozenset({
    ".pdf", ".docx", ".txt", ".md", ".csv", ".json", ".log",
    ".py", ".js", ".ts", ".html", ".xml", ".yaml", ".yml",
})
MAX_INBOUND_DOC_BYTES = 10 * 1024 * 1024


def _xml_text(elem: ET.Element | None, path: str) -> str:
    if elem is None:
        return ""
    node = elem.find(path)
    if node is None or node.text is None:
        return ""
    return node.text.strip()


def extract_file_spec_from_xml(xml_text: str) -> tuple[str, str, int] | None:
    """Return `(mode, filename, expected_bytes)` for a direct (`file`) or quoted (`quoted_file`) doc."""
    raw = (xml_text or "").strip()
    if not raw:
        return None
    start = raw.find("<msg")
    if start < 0:
        start = raw.find("<appmsg")
    if start < 0:
        return None
    fragment = re.sub(r"<\?xml[^?]*\?>", "", raw[start:])
    try:
        root = ET.fromstring(fragment)
        appmsg = root if root.tag == "appmsg" else root.find("appmsg")
    except Exception:
        appmsg = None
    if appmsg is None:
        return None

    def _spec_from_node(node: ET.Element, mode: str) -> tuple[str, str, int] | None:
        t = _xml_text(node, "type")
        if t not in ("6", "74"):
            return None
        name = Path(_xml_text(node, "title").replace("\\", "/")).name.strip()
        if not name or Path(name).suffix.lower() not in INBOUND_DOC_EXTS:
            return None
        try:
            size = int(_xml_text(node, "appattach/totallen") or "0")
        except ValueError:
            size = 0
        if size > MAX_INBOUND_DOC_BYTES:
            return None
        return mode, name, max(0, size)

    direct = _spec_from_node(appmsg, "file")
    if direct is not None:
        return direct
    if _xml_text(appmsg, "type") == "57":
        refer_raw = _xml_text(appmsg, "refermsg/content")
        r_start = refer_raw.find("<msg")
        if r_start < 0:
            r_start = refer_raw.find("<appmsg")
        if r_start >= 0:
            try:
                r_root = ET.fromstring(re.sub(r"<\?xml[^?]*\?>", "", refer_raw[r_start:]))
                r_app = r_root if r_root.tag == "appmsg" else r_root.find("appmsg")
                if r_app is not None:
                    return _spec_from_node(r_app, "quoted_file")
            except Exception:
                return None
    return None


def _wechat_file_roots(account: str = "") -> list[Path]:
    docs = Path.home() / "Documents"
    roots: list[Path] = []
    xw = docs / "xwechat_files"
    if xw.is_dir():
        acct_dirs = sorted(
            (p for p in xw.iterdir() if p.is_dir()),
            key=lambda p: (0 if account and p.name.startswith(account) else 1, p.name),
        )
        for d in acct_dirs:
            mf = d / "msg" / "file"
            if mf.is_dir():
                roots.append(mf)
    wf = docs / "WeChat Files"
    if wf.is_dir():
        acct_dirs = sorted(
            (p for p in wf.iterdir() if p.is_dir()),
            key=lambda p: (0 if account and p.name == account else 1, p.name),
        )
        for d in acct_dirs:
            fs = d / "FileStorage" / "File"
            if fs.is_dir():
                roots.append(fs)
    return roots


def find_wechat_received_file(
    filename: str,
    *,
    expected_size: int = 0,
    account: str = "",
    wait_s: float = 0.0,
) -> Path | None:
    safe_name = Path(str(filename or "").replace("\\", "/")).name.strip()
    if not safe_name or Path(safe_name).suffix.lower() not in INBOUND_DOC_EXTS:
        return None
    stem = Path(safe_name).stem
    ext = Path(safe_name).suffix
    deadline = time.monotonic() + max(0.0, wait_s)
    while True:
        best_any: tuple[float, Path] | None = None
        for root in _wechat_file_roots(account):
            try:
                subdirs = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)
            except OSError:
                continue
            for sub in subdirs[:6]:
                exact = sub / safe_name
                cands = [exact] if exact.is_file() else []
                if not cands:
                    try:
                        cands = [
                            p for p in sub.iterdir()
                            if p.is_file() and p.suffix.lower() == ext.lower()
                            and (p.name == safe_name or p.stem.startswith(stem + "("))
                        ]
                    except OSError:
                        cands = []
                for cand in cands:
                    try:
                        st = cand.stat()
                    except OSError:
                        continue
                    if st.st_size <= 0 or st.st_size > MAX_INBOUND_DOC_BYTES:
                        continue
                    if expected_size > 0 and st.st_size == expected_size:
                        return cand
                    if best_any is None or st.st_mtime > best_any[0]:
                        best_any = (st.st_mtime, cand)
        if best_any is not None and (expected_size <= 0 or time.monotonic() >= deadline):
            return best_any[1]
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.3)


def attach_inbound_document(payload: dict, raw_xml: str, *, account: str = "") -> bool:
    """If an inbound or quoted message references a supported local WeChat doc, attach it as base64."""
    spec = extract_file_spec_from_xml(raw_xml)
    if spec is None:
        return False
    mode, filename, expected_size = spec
    path = find_wechat_received_file(
        filename,
        expected_size=expected_size,
        account=account,
        wait_s=3.0 if mode == "file" else 0.0,
    )
    if path is None:
        return False
    try:
        raw = path.read_bytes()
    except OSError:
        return False
    if not raw or len(raw) > MAX_INBOUND_DOC_BYTES:
        return False
    b64 = base64.b64encode(raw).decode("ascii")
    if mode == "quoted_file":
        payload["quotedFileBase64"] = b64
        payload["quotedFileName"] = filename
    else:
        payload["fileBase64"] = b64
        payload["fileName"] = filename
    print(f"[inbound:doc] mode={mode} name={filename!r} bytes={len(raw)}", flush=True)
    return True
