"""Translate adapter image uploads to locally generated, size-bounded handles."""
import base64
import uuid

from wechat_agent.core.document_extract import MAX_DOC_BYTES, sanitize_doc_filename
from wechat_agent.core.forward_media import MAX_BYTES, MAX_ARCHIVE_IMAGES, MAX_TOTAL, archived_forward, resolve_forward
from wechat_agent.core.preprocess import MAX_RAW_PAYLOAD_CHARS, parse_wechat_appmsg_xml, preprocess_inbound
from wechat_agent.types import MediaAttachment


def receive_documents(body, folder) -> tuple[MediaAttachment, ...]:
    """Accept bounded base64 document uploads (direct or quoted) into local `doc_*` handles."""
    specs = (
        ("fileBase64", "fileName", "file"),
        ("quotedFileBase64", "quotedFileName", "quoted_file"),
    )
    out: list[MediaAttachment] = []
    for b64_key, name_key, kind in specs:
        payload = str(body.get(b64_key) or "").strip()
        if not payload or len(payload) > 4 * ((MAX_DOC_BYTES + 2) // 3) + 16:
            continue
        meta = sanitize_doc_filename(str(body.get(name_key) or ""))
        if not meta:
            continue
        safe_name, ext, mime = meta
        try:
            data = base64.b64decode(payload, validate=True)
            if not data or len(data) > MAX_DOC_BYTES:
                continue
            if ext == ".pdf" and not data[:16].lstrip().startswith(b"%PDF-"):
                continue
            if ext == ".docx" and not data.startswith(b"PK"):
                continue
            folder.mkdir(parents=True, exist_ok=True)
            key = "doc_" + uuid.uuid4().hex
            path = folder / (key + ext)
            with path.open("xb") as fh:
                fh.write(data)
            out.append(MediaAttachment(
                kind=kind,
                mime=mime,
                local_path=str(path),
                media_id=key,
                caption=safe_name,
            ))
        except (ValueError, OSError):
            continue
    return tuple(out)


def cached_forward(runtime, body):
    """A scoped yes/no probe so a repeated quote need not open the WeChat desktop."""
    account = str(body.get("accountId") or "").strip()
    cid = str(body.get("conversationId") or "").strip()
    group = cid.endswith("@chatroom")
    if (not cid or not account or group != bool(body.get("isGroup"))
            or (group and not runtime.is_group_enabled(cid))):
        return False
    scope = ("group:" if group else "dm:") + cid
    quote = preprocess_inbound(fallback_text="", raw_msg_type=str(body.get("rawMsgType") or ""),
                               raw_payload=str(body.get("rawPayload") or "")[:MAX_RAW_PAYLOAD_CHARS], has_media=False)
    if quote.msg_type != "quote" or not quote.refer_svrid:
        return False
    with runtime.db.read() as conn:
        row = archived_forward(conn, account_id=account, scope_id=scope, server_id=quote.refer_svrid)
        if not row or not row["handles"]:
            return False
        ref = resolve_forward(conn, event_id=row["event_id"], scope_id=scope, account_id=account,
                              root=runtime.config.media_dir, question=quote.content)
    parsed = parse_wechat_appmsg_xml(row["raw_payload"])
    if not parsed or not parsed.forward_paths:
        return False
    eligible = range(1, min(MAX_ARCHIVE_IMAGES, len(parsed.forward_paths)) + 1)
    targets = set(eligible)
    if ref.requested:
        targets.intersection_update(ref.requested)
    return targets.issubset(ref.available_indices)


def receive_quoted_images(runtime, body, scope_id):
    source = str(body.get("forwardSourceServerMsgId") or "")
    account = str(body.get("accountId") or "").strip()
    if not source or not account or not body.get("forwardImages"):
        return ()
    with runtime.db.read() as conn:
        row = archived_forward(conn, account_id=account, scope_id=scope_id, server_id=source)
    if not row:
        return ()
    parsed = parse_wechat_appmsg_xml(row["raw_payload"])
    if not parsed or parsed.msg_type != "forward":
        return ()
    return receive_images(body, runtime.config.media_dir, archived=parsed)


def receive_images(body, folder, *, archived=None):
    images = body.get("forwardImages")
    merged = isinstance(images, list) and bool(images)
    if merged:
        raw = str(body.get("rawPayload") or "")[:MAX_RAW_PAYLOAD_CHARS]
        parsed = preprocess_inbound(fallback_text="", raw_msg_type=str(body.get("rawMsgType") or ""),
                                    raw_payload=raw, has_media=False)
        if archived is not None:
            source = str(body.get("forwardSourceServerMsgId") or "")
            if parsed.msg_type != "quote" or not source or source != parsed.refer_svrid:
                return ()
            parsed = archived
        if parsed.msg_type != "forward" or not parsed.forward_paths:
            return ()
        positions = {path: i for i, path in enumerate(parsed.forward_paths[:MAX_ARCHIVE_IMAGES], 1)}
        # Old adapters supply an ordered list. New uploads are sparse and must all be labelled.
        labelled = archived is not None or any(isinstance(x, dict) and "recordPath" in x for x in images[:MAX_ARCHIVE_IMAGES])
        uploads = {}
        for i, item in enumerate(images[:MAX_ARCHIVE_IMAGES], 1):
            if not isinstance(item, dict):
                continue
            index = positions.get(str(item.get("recordPath") or "")) if labelled else i
            if index and index <= len(positions):
                uploads.setdefault(index, item)
    else:
        if archived is not None:
            return ()
        uploads = {0: body}
    result = []
    total = 0
    for index, item in sorted(uploads.items()):
        payload = str(item.get("imageBase64") or "").strip()
        if not payload or (merged and len(payload) > 4 * ((MAX_BYTES + 2) // 3)):
            continue
        try:
            data = base64.b64decode(payload, validate=merged)
            if not data or (merged and (len(data) > MAX_BYTES or total + len(data) > MAX_TOTAL)):
                continue
            mime = str(item.get("imageMime") or "image/jpeg")
            ext = ".png" if "png" in mime else ".jpg"
            if merged:
                if data.startswith(b"\x89PNG\r\n\x1a\n"):
                    ext, mime = ".png", "image/png"
                elif data.startswith(b"\xff\xd8\xff"):
                    ext, mime = ".jpg", "image/jpeg"
                else:
                    continue
            folder.mkdir(parents=True, exist_ok=True)
            key = "img_" + uuid.uuid4().hex
            path = folder / (key + ext)
            with path.open("xb") as file:
                file.write(data)
            total += len(data)
            kind = "sticker" if not merged and item.get("mediaKind") == "sticker" else "image"
            caption = f"(转发记录第 {index} 张图，位置 {parsed.forward_paths[index - 1]})" if merged else ""
            result.append(MediaAttachment(kind=kind, mime=mime, local_path=str(path), media_id=key,
                                          forward_index=index, caption=caption))
        except (ValueError, OSError):
            continue
    return tuple(result)
