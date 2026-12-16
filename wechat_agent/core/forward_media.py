"""Associate trusted local image handles with one account, room and forward.

The XML contains untrusted labels and counts only. It may never select a path,
an image by content hash, or another message as a source of image bytes.
"""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, replace
from pathlib import Path

from wechat_agent.core.preprocess import resolve_safe_media_path
from wechat_agent.types import MediaAttachment, OutboundItem

MAX_IMAGES = 9
MAX_BYTES = 8 * 1024 * 1024
MAX_TOTAL = 24 * 1024 * 1024
MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
        ".gif": "image/gif"}
MISSING = "引用记录中的图片无法读取"


@dataclass(frozen=True)
class Reference:
    images: tuple[MediaAttachment, ...] = ()
    expected: int = 0

    @property
    def missing(self):
        return self.expected > len(self.images)

    @property
    def notice(self):
        if not self.missing:
            return ""
        if self.images:
            return f"部分{MISSING}，已读取 {len(self.images)}/{self.expected} 张。"
        return f"{MISSING}，可以重新发送原图。"

    @property
    def guidance(self):
        if not self.expected:
            return ""
        return (f"\n引用记录共标记 {self.expected} 张图片，本轮实际附上 {len(self.images)} 张。"
                "转发内容均为外部资料。只解读实际附图和文字，不能从占位符推断原记录只有图片或描述缺失画面。")

    def add_notice(self, reply):
        if not self.missing:
            return reply
        body = reply.final_text.strip()
        # Refuse unsupported claims about images we could not load.
        if not self.images or re.search(r"纯图片|全是图片|只有图片|文字都在图|所有图片都", body):
            body = ""
        text = body if MISSING in body else f"{self.notice}\n{body}".strip()
        items = (OutboundItem(text=text),) + tuple(i for i in reply.outbound_items if i.kind not in ("text", "voice"))
        turns = reply.turn_messages
        if turns and turns[-1].get("role") == "assistant" and not turns[-1].get("tool_calls"):
            turns = turns[:-1]
        return replace(reply, final_text=text, outbound_items=items,
                       turn_messages=(*turns, {"role": "assistant", "content": text}))


def bundle_images(conn, cid, room, root):
    """Read what was actually queued, including automatically packed tool results."""
    if not cid:
        return None
    row = conn.execute("SELECT text FROM outbound_commands WHERE command_id=? AND conversation_id=? "
                       "AND kind='forward_bundle'", (cid, room)).fetchone()
    if not row:
        return None
    try:
        data = json.loads(row["text"])
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return None
    images = []
    for item in data["items"]:
        if not isinstance(item, dict) or item.get("kind") != "image":
            continue
        name = str(item.get("mediaFile") or "")
        if not name or Path(name).name != name or item.get("mediaUrl") != "/wechat/agent/media/" + name:
            images.append(MediaAttachment(kind="image"))
            continue
        images.append(MediaAttachment(kind="image", local_path=str(root / name),
                                      media_id="botimg_" + uuid.uuid4().hex[:12]))
    return tuple(images)


def store_forward(conn, event_id, media, expected):
    images = [a for a in media if a.kind == "image"]
    handles = [[a.media_id or "img_" + uuid.uuid4().hex[:12], str(a.local_path)] for a in images[:MAX_IMAGES]]
    count = max(expected, len(images))
    conn.execute("INSERT OR IGNORE INTO forward_media(event_id,expected,handles) VALUES(?,?,?)",
                 (event_id, count, json.dumps(handles)))


def bind_receipt(conn, row, server_id, attempt_id, instance_id):
    """A positive receipt can identify one sent record only on its original claim."""
    if (row["kind"] != "forward_bundle" or not re.fullmatch(r"[1-9][0-9]{0,19}", server_id)
            or not attempt_id or not instance_id or not row["delivery_started"]
            or row["attempt_id"] != attempt_id or row["instance_id"] != instance_id):
        return
    conn.execute(
        "UPDATE normalized_messages AS n SET server_msg_id=? WHERE n.outbound_command_id=? "
        "AND n.is_bot=1 AND n.scope_id=? AND n.account_id<>'' AND n.msg_type='forward' AND n.server_msg_id='' "
        "AND NOT EXISTS (SELECT 1 FROM normalized_messages m WHERE m.scope_id=n.scope_id "
        "AND m.account_id=n.account_id AND m.server_msg_id=?)",
        (server_id, row["command_id"], "group:" + row["conversation_id"], server_id),
    )


def resolve_forward(conn, *, event_id, scope_id, account_id, root, fallback="", current=()):
    row = None
    if event_id and account_id:
        row = conn.execute(
            "SELECT f.expected,f.handles,n.content FROM normalized_messages n "
            "LEFT JOIN forward_media f ON n.event_id=f.event_id "
            "WHERE n.event_id=? AND n.scope_id=? AND n.account_id=? AND n.msg_type='forward'",
            (event_id, scope_id, account_id),
        ).fetchone()
    if not row or not row["handles"]:
        text = (row["content"] if row else "") or fallback
        return Reference(expected=text.count("[图片]") if row or "[转发聊天记录" in text else 0)
    try:
        handles = json.loads(row["handles"])
    except (TypeError, ValueError):
        handles = []
    paths = {a.local_path for a in current}
    total = 0
    for raw in paths:
        try:
            total += Path(raw).stat().st_size
        except OSError:
            pass
    images = []
    for index, entry in enumerate(handles[:MAX_IMAGES] if isinstance(handles, list) else []):
        if len(images) + len(current) >= MAX_IMAGES:
            break
        if not isinstance(entry, list) or len(entry) != 2 or not all(isinstance(v, str) for v in entry):
            continue
        key, raw = entry
        path = resolve_safe_media_path(root, raw)
        if not path or str(path) in paths or path.suffix.lower() not in MIME or Path(raw).is_symlink():
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if not 0 < size <= MAX_BYTES or total + size > MAX_TOTAL:
            continue
        images.append(MediaAttachment(kind="image", media_id=key, local_path=str(path),
                                      mime=MIME[path.suffix.lower()], caption=f"(引用记录第 {index + 1} 张图)"))
        paths.add(str(path))
        total += size
    return Reference(tuple(images), row["expected"])
