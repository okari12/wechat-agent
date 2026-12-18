"""Translate desktop rows into isolated messages. No database, GUI, or model access."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re
from xml.etree import ElementTree

from wechat_agent.core.links import ShareCard
from wechat_agent.v3.contracts import Message, Rejected, Scope, digest
from . import records

_TYPES = {"图片": ("image", "[图片]"), "语音": ("voice", "[语音]"), "视频": ("video", "[视频]"),
          "动画表情": ("sticker", "[动画表情]"), "表情包": ("sticker", "[表情包]"),
          "表情": ("sticker", "[表情]")}
_CARDS = ("文件/链接/卡片", "聊天记录", "引用", "卡片")
_PREFIX = re.compile(r"^([^:\r\n\s]{1,256}):\r?\n(.*)$", re.S)


@dataclass(frozen=True)
class Directory:
    aliases: dict[str, tuple[str, ...]]

    def unique(self, account: str):
        others = {name.casefold() for user, names in self.aliases.items() if user != account for name in names}
        return {name for name in self.aliases.get(account, ()) if name and name.casefold() not in others}

    def display(self, user):
        return next(iter(self.aliases.get(user, ())), "")


def numeric(value):
    raw = str(value or "")
    return raw if re.fullmatch(r"[1-9][0-9]{0,22}", raw) else ""


def source_key(server_id: str) -> str:
    if not numeric(server_id):
        raise Rejected("invalid_source")
    return "wx:" + digest(str(server_id))


def timestamp(row):
    try:
        seconds = Decimal(str(row["create_time"]))
        if not seconds.is_finite() or not 0 < seconds < 4102444800:
            raise Rejected("invalid_time")
        return int(seconds * 1000)
    except (InvalidOperation, KeyError, ArithmeticError):
        raise Rejected("invalid_time") from None


def row_key(row):
    server = numeric(row.get("server_id"))
    if server:
        return source_key(server)
    local = numeric(row.get("local_id"))
    if not local:
        raise Rejected("invalid_source")
    return "local:" + digest(timestamp(row), local, str(row.get("shard") or ""))


def _card(text):
    # An XML title is a new user request only for a native quote, never a forwarded record.
    empty = ("card", "[卡片]", "", "", "")
    if len(text) > 65536 or "<!" in text.replace("<![CDATA[", ""):
        return empty
    try:
        root = ElementTree.fromstring(text)
    except (ElementTree.ParseError, ValueError):
        return empty
    app = root if root.tag == "appmsg" else root.find("appmsg")
    if app is None:
        return empty
    title = (app.findtext("title") or "").strip()
    kind = (app.findtext("type") or "").strip()
    ref = numeric((app.findtext("refermsg/svrid") or "").strip())
    if kind == "57" and title and ref:
        return "text", title, source_key(ref), "", ""
    if kind == "19":
        return "card", "[转发聊天记录]", "", "", ""
    if kind in ("5", "33", "36", "51", "76"):
        link = (app.findtext("url") or "").strip()
        description = " ".join((app.findtext("des") or "").split())[:1024]
        card = ShareCard.from_fields(link, title, description)
        if card and len(link) <= 2048:
            return "card", title[:256], "", link, card.description
    return "card", title[:256] or "[卡片]", "", "", ""


def _address(text, aliases):
    for name in sorted(aliases, key=len, reverse=True):
        token = "@" + name
        if text.startswith(token) and (len(text) == len(token) or text[len(token)].isspace()):
            return True, text[len(token):].lstrip()
    return False, text


def decode(scope: Scope, row, directory: Directory, *, resolve=lambda key: "") -> Message | None:
    """The caller binds the conversation. Never use a quoted or forwarded author's ID."""
    sender = str(row.get("sender_username") or "").strip()
    if sender == scope.account or row.get("is_self") is True:
        return None
    has_group_header = scope.kind == "group" and sender == scope.peer
    if not sender or sender.isdecimal() or has_group_header:
        if str(row.get("sender_id")) == "2":
            return None
        sender = ""
    content = row.get("content")
    text = content.strip() if isinstance(content, str) else ""
    if scope.kind == "dm":
        if sender and sender != scope.peer:
            return None
        sender = scope.peer
    else:
        prefix = _PREFIX.match(text)
        if prefix:
            candidate, rest = prefix.groups()
            if has_group_header and candidate in directory.aliases:
                sender = candidate
            if candidate == sender:
                text = rest.strip()
        if not sender or sender == scope.account or sender == scope.peer:
            return None
    kind = row.get("type")
    if not isinstance(kind, str):
        raise Rejected("invalid_kind")
    reply, images, incomplete = "", (), False
    link, description = "", ""
    if kind in _TYPES:
        kind, text = _TYPES[kind]
    elif kind in _CARDS:
        item = records.record(text)
        if item and item.entries:
            kind, text = "card", item.summary()
            images, incomplete = item.paths, records.incomplete(item)
        else:
            kind, text, reply, link, description = _card(text)
    elif kind == "文本":
        kind = "text"
    else:
        return None
    addressed = False
    if kind == "text":
        if scope.kind == "dm":
            addressed = True
        else:
            addressed, text = _address(text, directory.unique(scope.account))
        if reply:
            verified = resolve(reply)
            if verified:
                addressed, reply = True, verified
    return Message(row_key(row), sender, text, timestamp(row), addressed=addressed, kind=kind,
                   reply_to=reply, author=directory.display(sender)[:256],
                   images=images, images_incomplete=incomplete, link=link, description=description)
