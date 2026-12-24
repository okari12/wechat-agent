"""Safe, bounded text extraction for inbound document attachments (PDF, DOCX, plain text)."""

from __future__ import annotations

import re
import sys
from pathlib import Path

_SHARED_VENV_SITE_LOADED = False


def _ensure_shared_doc_deps() -> None:
    """Fallback to the shared `.venv-browser` site-packages when the release venv is pinned offline."""
    global _SHARED_VENV_SITE_LOADED
    if _SHARED_VENV_SITE_LOADED:
        return
    _SHARED_VENV_SITE_LOADED = True
    roots = (
        Path(__file__).resolve().parents[2] / ".venv-browser",
        Path("/opt/wechat-agent-shared/.venv-browser"),
    )
    for root in roots:
        if not root.is_dir():
            continue
        for site in sorted(root.glob("lib/python*/site-packages")):
            s = str(site)
            if site.is_dir() and s not in sys.path:
                sys.path.append(s)

ALLOWED_DOC_EXTENSIONS = frozenset({
    ".pdf", ".docx", ".txt", ".md", ".csv", ".json", ".log",
    ".py", ".js", ".ts", ".html", ".xml", ".yaml", ".yml",
})
PLAIN_TEXT_EXTENSIONS = ALLOWED_DOC_EXTENSIONS - {".pdf", ".docx"}
MAX_DOC_BYTES = 10 * 1024 * 1024  # 10 MiB
MAX_PLAIN_READ_BYTES = 2 * 1024 * 1024
MAX_PDF_PAGES = 30
MAX_DOC_CHARS = 12_000

_DOC_MIME_BY_EXT = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".csv": "text/csv",
    ".json": "application/json",
    ".log": "text/plain",
    ".py": "text/x-python",
    ".js": "text/javascript",
    ".ts": "text/typescript",
    ".html": "text/html",
    ".xml": "application/xml",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
}


def sanitize_doc_filename(raw_name: str) -> tuple[str, str, str] | None:
    """Return `(safe_basename, ext, mime)` if `raw_name` has an allowed document extension."""
    cleaned = str(raw_name or "").replace("\\", "/").strip()
    if not cleaned:
        return None
    name = Path(cleaned).name.strip()
    if not name or name in (".", "..") or "\x00" in name:
        return None
    ext = Path(name).suffix.lower()
    if ext not in ALLOWED_DOC_EXTENSIONS:
        return None
    safe = name[:140]
    return safe, ext, _DOC_MIME_BY_EXT.get(ext, "application/octet-stream")


def _clean_text(raw: str, max_chars: int) -> str:
    text = (raw or "").replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) > max_chars:
        return text[:max_chars].rstrip() + "\n…（正文过长已截断）"
    return text


def _extract_pdf(path: Path, max_chars: int) -> str:
    try:
        from pypdf import PdfReader
    except ImportError:
        _ensure_shared_doc_deps()
        try:
            from pypdf import PdfReader
        except ImportError:
            return "[服务端未安装 PDF 解析组件，暂时无法提取 PDF 正文]"
    try:
        reader = PdfReader(str(path))
        if getattr(reader, "is_encrypted", False):
            try:
                if not reader.decrypt(""):
                    return "[PDF 已加密，无法读取正文]"
            except Exception:
                return "[PDF 已加密，无法读取正文]"
        total_pages = len(reader.pages)
        chunks: list[str] = []
        used = 0
        for idx, page in enumerate(reader.pages[:MAX_PDF_PAGES], 1):
            page_text = (page.extract_text() or "").strip()
            if not page_text:
                continue
            header = f"--- 第 {idx} 页 ---\n" if total_pages > 1 else ""
            piece = header + page_text
            chunks.append(piece)
            used += len(piece)
            if used >= max_chars + 400:
                break
        joined = _clean_text("\n\n".join(chunks), max_chars)
        if len(joined) < 20:
            return f"[PDF 共 {total_pages} 页，未提取到可复制文字，可能为扫描件或纯图片版]"
        if total_pages > MAX_PDF_PAGES and "已截断" not in joined:
            joined += f"\n…（共 {total_pages} 页，仅读取前 {MAX_PDF_PAGES} 页）"
        return joined
    except Exception as exc:
        return f"[无法解析 PDF 正文：{type(exc).__name__}]"


def _extract_docx(path: Path, max_chars: int) -> str:
    try:
        import docx
    except ImportError:
        _ensure_shared_doc_deps()
        try:
            import docx
        except ImportError:
            return "[服务端未安装 Word 解析组件，暂时无法提取 DOCX 正文]"
    try:
        doc = docx.Document(str(path))
        lines: list[str] = []
        used = 0
        for para in doc.paragraphs:
            t = (para.text or "").strip()
            if not t:
                continue
            lines.append(t)
            used += len(t) + 1
            if used >= max_chars + 400:
                break
        if used < max_chars + 400:
            for table in doc.tables:
                for row in table.rows:
                    cells = [c.text.strip().replace("\n", " ") for c in row.cells]
                    row_text = " | ".join(c for c in cells if c)
                    if row_text:
                        lines.append(row_text)
                        used += len(row_text) + 1
                        if used >= max_chars + 400:
                            break
                if used >= max_chars + 400:
                    break
        joined = _clean_text("\n".join(lines), max_chars)
        return joined or "[DOCX 文件为空或无可读文字]"
    except Exception as exc:
        return f"[无法解析 DOCX 正文：{type(exc).__name__}]"


def _extract_plain(path: Path, max_chars: int) -> str:
    try:
        with path.open("rb") as fh:
            raw = fh.read(MAX_PLAIN_READ_BYTES)
    except OSError as exc:
        return f"[无法读取文件内容：{type(exc).__name__}]"
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("utf-8", errors="replace")
    cleaned = _clean_text(text, max_chars)
    return cleaned or "[文本文件为空]"


def extract_document_text(path: Path, filename: str = "", *, max_chars: int = MAX_DOC_CHARS) -> str:
    """Extract clean, bounded text from a stored local document file."""
    if not path.is_file():
        return "[文件已过期或不存在]"
    ext = (Path(filename).suffix or path.suffix).lower()
    if ext == ".pdf":
        return _extract_pdf(path, max_chars)
    if ext == ".docx":
        return _extract_docx(path, max_chars)
    if ext in PLAIN_TEXT_EXTENSIONS:
        return _extract_plain(path, max_chars)
    return f"[暂不支持解析 {ext or '未知'} 格式文件正文]"
