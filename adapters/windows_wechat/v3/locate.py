"""Map a scoped native message to one visible bubble, without scrolling or opening it."""
from __future__ import annotations

import re
from dataclasses import dataclass

from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.delivery.addressing import member_id, source_id

from ..managed import RecordViewer, _aligned_row, _compact, message_anchors
from . import documents, records
from .inbound import check_account, directory
from .messages import decode, numeric, row_key, source_key

TEXT = "mmui::ChatTextItemView"
FILES = ("mmui::ChatBubbleItemView", "mmui::ChatFileItemView", "mmui::ChatAppMsgItemView")


@dataclass(frozen=True)
class Bubble:
    node: object
    source: str
    bounds: tuple
    role: str
    label: str

    def current(self):
        return (self.bounds == bounds(self.node) and not getattr(self.node, "IsOffscreen", False)
                and self.node.ClassName == self.role and self.node.Name == self.label)


def bounds(node):
    r = node.BoundingRectangle
    return r.left, r.top, r.right, r.bottom


def is_video(node):
    """WeChat 4.x also renders short videos in generic and reference bubbles."""
    if node.ClassName == "mmui::ChatVideoItemView":
        return True
    return node.ClassName in ("mmui::ChatBubbleItemView", "mmui::ChatBubbleReferItemView") and bool(
        re.fullmatch(r"(?:视频|video|\[(?:视频|video)\])(?:\s*\d{1,3}:[0-5]\d(?::[0-5]\d)?)?",
                     (node.Name or "").strip(), re.IGNORECASE))


def _sources(scope, row):
    if numeric(row.get("server_id")):
        yield source_id(scope.key, row_key(row))
    if numeric(row.get("local_id")):
        try:
            yield source_id(scope.key, row_key(dict(row, server_id=None)))
        except Rejected:
            return


def _match(nodes, recent, position, document):
    target = recent[position]
    anchors = message_anchors(recent, position)
    rows = [(n.ClassName, n.Name or "") for n in nodes]
    index, votes = _aligned_row(rows, anchors)
    if len(votes) > 1:
        return None, "ambiguous"
    if index is not None and not 0 <= index < len(nodes):
        return None, "offscreen"
    # A text must match exactly. Repeated text and non-text bubbles also need
    # two distinct, independently positioned neighbours to resolve their rank.
    if target["type"] == "文本" and not document:
        text = records.content(target.get("content"))
        text = text.removeprefix(str(target.get("sender_username")) + ":\n")
        text = text.strip()
        matches = [i for i, (kind, name) in enumerate(rows)
                   if kind in (TEXT, "mmui::ChatBubbleItemView") and name.strip().replace("\r\n", "\n") == text]
        if not matches:
            return None, "offscreen"
        if len(matches) != 1 or not text:
            return None, "ambiguous"
        candidate = matches[0]
        if index is None and _compact(text) not in anchors:
            return None, "ambiguous"
        if index is not None and candidate != index:
            return None, "ambiguous"
        return nodes[candidate], ""
    if index is None:
        return None, "ambiguous"
    node = nodes[index]
    if document:
        if node.ClassName in FILES and document.name in (node.Name or "").splitlines():
            return node, ""
    elif ((target["type"] == "图片" and RecordViewer._is_image(node))
          or (target["type"] == "视频" and is_video(node))):
        return node, ""
    elif target["type"] in ("文件", "卡片", "文件/链接/卡片") and node.ClassName in FILES:
        from .messages import _card
        raw = records.content(target.get("content"))
        attachment = documents.card(raw)
        title = attachment.name if attachment else _card(raw)[1]
        if title and title != "[卡片]" and title in (node.Name or "").splitlines():
            return node, ""
    return None, "unsupported"


def _recent(chat, scope):
    """Resolve server and local aliases against the same bounded, chat-scoped rows."""
    for row in chat.get_messages(scope.peer, limit=96) or ():
        if not numeric(row.get("server_id")) and (full := records.native_row(chat, scope, row)):
            row = dict(row, server_id=full["server_id"], content=full.get("content") or row.get("content"))
        yield dict(row, content=records.content(row.get("content")).replace("\r\n", "\n"))


def visible(desktop, source, *, sender=None, document=None):
    """Resolve an opaque source and sender against this room's local history only."""
    if not desktop.ready():
        return None, "unavailable"
    scope, chat = desktop.scope, desktop.chat
    recent = list(_recent(chat, scope))
    hits = [i for i, r in enumerate(recent) if source in _sources(scope, r)]
    if len(hits) != 1:
        return None, "ambiguous" if hits else "offscreen"
    position = hits[0]
    row = recent[position]
    sid = numeric(row.get("server_id"))
    if not sid or any(row.get(k) not in (None, "", scope.peer) for k in ("talker", "conversation_id", "conversationId")):
        return None, "unavailable"
    if document:
        full = records.native_row(chat, scope, row)
        if not full or documents.card(full.get("content")) != document:
            return None, "unavailable"
    else:
        names = directory(chat, scope, check_account(chat, scope))
        msg = decode(scope, row, names)
        if not msg or member_id(scope.key, msg.actor) != sender:
            return None, "unavailable"
    panel = desktop.gui._get_uia()._message_list()
    if panel is None:
        return None, "offscreen"
    nodes = [r for r in RecordViewer._visible(panel) if r.ClassName != "mmui::ChatItemView"]
    node, reason = _match(nodes, recent, position, document)
    if node is None:
        return None, reason
    box = bounds(node)
    left, top, right, bottom = bounds(panel)
    if (not (left <= box[0] < box[2] <= right and top <= box[1] < box[3] <= bottom)
            or getattr(node, "IsOffscreen", False) or not desktop.ready()):
        return None, "offscreen"
    return Bubble(node, source_key(sid), box, node.ClassName, node.Name), ""
