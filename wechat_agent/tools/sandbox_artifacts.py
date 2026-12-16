"""Validate and retrieve artifacts. No WeChat delivery occurs in this layer."""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
from typing import Any
import uuid

import httpx

from wechat_agent.types import OutboundItem

MAX_IMAGES = 9
MAX_FILES = 3
MAX_VIDEOS = 1
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_FILE_BYTES = 15 * 1024 * 1024
MAX_VIDEO_BYTES = 50 * 1024 * 1024
ALLOWED_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
ALLOWED_VIDEO_EXTS = frozenset({".mp4"})
# Safe non-executable attachment extensions allowed to be sent as WeChat files.
# Explicitly excludes Windows/OS executables (.exe/.bat/.cmd/.ps1/.vbs/.msi/.dll/.scr/.com/.sh/.lnk).
ALLOWED_FILE_EXTS = frozenset({
    ".html", ".htm", ".txt", ".md", ".csv", ".tsv", ".json", ".yaml", ".yml",
    ".xml", ".py", ".js", ".ts", ".css", ".svg", ".sql", ".log", ".ini",
    ".pdf", ".docx", ".xlsx", ".pptx", ".zip", ".tar", ".gz",
})
SANDBOX_DOWNLOAD_TIMEOUT_S = 15.0


def workspace_path(path: str) -> str | None:
    raw = str(path or "").strip().replace("\\", "/")
    rel = PurePosixPath(raw)
    if (not raw or len(raw) > 512 or str(rel) == "." or rel.is_absolute() or ".." in rel.parts
            or PureWindowsPath(raw).drive or re.search(r"[\x00-\x1f\x7f:]", raw)):
        return None
    return str(rel)


def requested_paths(values):
    if not isinstance(values, list):
        return []
    return list(dict.fromkeys(workspace_path(item) or item.strip()
                              for item in values if isinstance(item, str) and item.strip()))


def _save_image_bytes(media_dir: Path, raw: bytes, ext: str = ".png") -> OutboundItem | None:
    if not raw or len(raw) > MAX_IMAGE_BYTES:
        return None
    clean_ext = ext.lower() if ext.lower() in ALLOWED_IMAGE_EXTS else ".png"
    media_dir.mkdir(parents=True, exist_ok=True)
    fname = f"sandbox_{uuid.uuid4().hex[:12]}{clean_ext}"
    out_path = media_dir / fname
    out_path.write_bytes(raw)
    return OutboundItem(
        kind="image",
        media_url=f"/wechat/agent/media/{fname}",
        media_file=fname,
    )


def _sanitize_display_filename(name: str, ext: str) -> str:
    stem = Path(name).stem
    clean_stem = re.sub(r"[^a-zA-Z0-9._\-\u4e00-\u9fff]+", "_", stem).strip("._-")
    if not clean_stem:
        clean_stem = "attachment"
    return f"{clean_stem[:60]}{ext.lower()}"


def _save_file_bytes(media_dir: Path, raw: bytes, original_name: str) -> OutboundItem | None:
    if not raw or len(raw) > MAX_FILE_BYTES:
        return None
    ext = Path(original_name).suffix.lower()
    if ext not in ALLOWED_FILE_EXTS:
        return None
    display_name = _sanitize_display_filename(original_name, ext)
    # Keep disk/URL filename strictly ASCII-safe & unique while preserving human display_name in media_file
    ascii_stem = re.sub(r"[^a-zA-Z0-9_-]+", "_", Path(display_name).stem).strip("_") or "file"
    stored_name = f"sfile_{uuid.uuid4().hex[:10]}_{ascii_stem[:28]}{ext}"
    media_dir.mkdir(parents=True, exist_ok=True)
    out_path = media_dir / stored_name
    out_path.write_bytes(raw)
    return OutboundItem(
        kind="file",
        media_url=f"/wechat/agent/media/{stored_name}",
        media_file=display_name,
    )


def _extract_ipython_images(
    payload: dict[str, Any],
    media_dir: Path,
    overflow_names: list[str] | None = None,
) -> list[OutboundItem]:
    items: list[OutboundItem] = []
    data = payload.get("data")
    if not isinstance(data, dict):
        return items
    output = data.get("output")
    raw_images: Any = None
    if isinstance(output, dict):
        raw_images = output.get("images")
    elif isinstance(data.get("images"), list):
        raw_images = data.get("images")
    if not isinstance(raw_images, list):
        return items

    for idx, entry in enumerate(raw_images):
        if len(items) >= MAX_IMAGES:
            if overflow_names is not None:
                overflow_names.extend(
                    f"inline_image_{j + 1}.png" for j in range(idx, len(raw_images))
                )
            break
        b64_str = ""
        ext = ".png"
        if isinstance(entry, str):
            b64_str = entry
        elif isinstance(entry, dict):
            for mime, candidate_ext in (
                ("image/png", ".png"),
                ("image/jpeg", ".jpg"),
                ("image/gif", ".gif"),
                ("image/webp", ".webp"),
            ):
                if isinstance(entry.get(mime), str) and entry[mime].strip():
                    b64_str = entry[mime].strip()
                    ext = candidate_ext
                    break
            if not b64_str and isinstance(entry.get("data"), str):
                b64_str = entry["data"].strip()
        if not b64_str:
            continue
        if "," in b64_str and b64_str.startswith("data:"):
            b64_str = b64_str.split(",", 1)[1]
        if len(b64_str) > ((MAX_IMAGE_BYTES + 2) // 3) * 4:
            continue
        try:
            raw = base64.b64decode(b64_str, validate=False)
        except Exception:
            continue
        item = _save_image_bytes(media_dir, raw, ext=ext)
        if item is not None:
            items.append(item)
    return items


def _save_video_bytes(media_dir: Path, raw: bytes, original_name: str) -> OutboundItem | None:
    if not raw or len(raw) > MAX_VIDEO_BYTES:
        return None
    ext = Path(original_name).suffix.lower()
    if ext not in ALLOWED_VIDEO_EXTS:
        return None
    display_name = _sanitize_display_filename(original_name, ext)
    ascii_stem = re.sub(r"[^a-zA-Z0-9_-]+", "_", Path(display_name).stem).strip("_") or "video"
    stored_name = f"svid_{uuid.uuid4().hex[:10]}_{ascii_stem[:24]}{ext}"
    media_dir.mkdir(parents=True, exist_ok=True)
    out_path = media_dir / stored_name
    out_path.write_bytes(raw)
    return OutboundItem(
        kind="video",
        media_url=f"/wechat/agent/media/{stored_name}",
        media_file=display_name,
    )


@dataclass
class Artifacts:
    items: list[OutboundItem] = field(default_factory=list)
    retrieved: list[str] = field(default_factory=list)
    failures: dict[str, str] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    timed_out: bool = False

    def fail(self, path, reason):
        self.failures[path] = reason
        if reason in {"invalid_path", "unsupported_type"}:
            self.rejected.append(path)
        elif reason in {"count_limit", "not_attempted", "execution_failed"}:
            self.skipped.append(path)
        else:
            self.missing.append(path)


def _download(client, endpoint, headers, path, max_bytes, remaining):
    with client.stream("GET", endpoint, headers=headers, params={"path": path},
                       timeout=min(SANDBOX_DOWNLOAD_TIMEOUT_S, remaining())) as response:
        if response.status_code != 200:
            return None, "not_found" if response.status_code == 404 else "download_failed"
        size = response.headers.get("Content-Length", "")
        if size.isdigit() and int(size) > max_bytes:
            return None, "too_large"
        buffer = bytearray()
        for chunk in response.iter_bytes():
            if remaining() <= 0:
                raise TimeoutError
            if len(buffer) + len(chunk) > max_bytes:
                return None, "too_large"
            buffer.extend(chunk)
        return (buffer, "") if buffer else (None, "empty")


def retrieve(client, endpoint, *, headers, paths, media_dir, existing_images, remaining, success):
    batch = Artifacts()
    slots = {"image": MAX_IMAGES - existing_images, "file": MAX_FILES, "video": MAX_VIDEOS}
    for path in paths:
        if not success:
            batch.fail(path, "execution_failed")
            continue
        if not workspace_path(path):
            batch.fail(path, "invalid_path")
            continue
        ext = Path(path).suffix.lower()
        if ext in ALLOWED_IMAGE_EXTS:
            kind, cap = "image", MAX_IMAGE_BYTES
        elif ext in ALLOWED_VIDEO_EXTS:
            kind, cap = "video", MAX_VIDEO_BYTES
        elif ext in ALLOWED_FILE_EXTS:
            kind, cap = "file", MAX_FILE_BYTES
        else:
            batch.fail(path, "unsupported_type")
            continue
        if slots[kind] <= 0:
            batch.fail(path, "count_limit")
            continue
        if batch.timed_out or remaining() <= 0.1:
            batch.timed_out = True
            batch.fail(path, "not_attempted")
            continue
        try:
            raw, reason = _download(client, endpoint, headers, path, cap, remaining)
            if reason:
                batch.fail(path, reason)
                continue
            if kind == "image":
                item = _save_image_bytes(media_dir, raw, ext=ext)
            elif kind == "file":
                item = _save_file_bytes(media_dir, raw, original_name=Path(path).name)
            else:
                item = _save_video_bytes(media_dir, raw, original_name=Path(path).name)
            if item is None:
                batch.fail(path, "save_failed")
                continue
            slots[kind] -= 1
            batch.items.append(item)
            batch.retrieved.append(path)
        except (TimeoutError, httpx.TimeoutException):
            batch.timed_out = True
            batch.fail(path, "timeout")
        except (ValueError, httpx.HTTPError, OSError):
            batch.fail(path, "download_failed")
    return batch
