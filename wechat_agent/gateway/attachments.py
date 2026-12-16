"""Translate adapter image uploads to locally generated, size-bounded handles."""
import base64
import uuid

from wechat_agent.core.forward_media import MAX_BYTES, MAX_IMAGES, MAX_TOTAL
from wechat_agent.core.preprocess import parse_wechat_appmsg_xml
from wechat_agent.types import MediaAttachment


def receive_images(body, folder):
    images = body.get("forwardImages")
    merged = isinstance(images, list) and bool(images)
    if merged:
        raw = str(body.get("rawPayload") or "")[:120_000]
        parsed = parse_wechat_appmsg_xml(raw)
        if not parsed or parsed.msg_type != "forward" or not parsed.forward_images:
            return ()
        uploads = images[:min(MAX_IMAGES, parsed.forward_images)]
    else:
        uploads = [body]
    result = []
    total = 0
    for item in uploads:
        if not isinstance(item, dict):
            continue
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
            result.append(MediaAttachment(kind=kind, mime=mime, local_path=str(path), media_id=key))
        except (ValueError, OSError):
            continue
    return tuple(result)
