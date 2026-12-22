"""Translate desktop rows into isolated messages. No database, GUI, or model access."""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree

from wechat_agent.core.links import ShareCard
from wechat_agent.v3.contracts import Message, Rejected, Scope, digest

from . import documents, records

_TYPES = {"图片": ("image", "[图片]"), "语音": ("voice", "[语音]"), "视频": ("video", "[视频]"),
          "动画表情": ("sticker", "[动画表情]"), "表情包": ("sticker", "[表情包]"),
          "表情": ("sticker", "[表情]")}
_CARDS = ("文件/链接/卡片", "聊天记录", "引用", "卡片")
_PREFIX = re.compile(r"^([^:\r\n\s]{1,256}):\r?\n(.*)$", re.DOTALL)


@dataclass(frozen=True)
class Directory:
    aliases: dict[str, tuple[str, ...]]
    public_names: dict[str, tuple[str,str]] = field(default_factory=dict)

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
    if kind not in ("6", "19", "57", "2000", "2001"):
        link = (app.findtext("url") or "").strip()
        description = " ".join((app.findtext("des") or "").split())[:1024]
        card = ShareCard.from_fields(link, title, description)
        if card and len(link) <= 2048:
            return "card", title[:256], "", link, card.description
    return "card", title[:256] or "[卡片]", "", "", ""


def _trim(text):
    # A pasted spreadsheet can end with empty tab-separated cells.
    return text.strip(" \r\n\u2005\u3000") if "\n" in text and "\t" in text else text.strip()


def _address(text, aliases, others=None):
    """Match standalone mentions at either edge. A second addressee makes the request ambiguous."""
    for name in sorted(aliases, key=len, reverse=True):
        token = "@" + name
        if text.startswith(token) and (len(text) == len(token) or text[len(token)].isspace()):
            body = text[len(token):].lstrip()
        elif text.endswith(token) and len(text) > len(token) and text[-len(token)-1].isspace():
            body = _trim(text[:-len(token)])
        else:
            continue
        if others is None:
            ambiguous = re.search(r"(?:^|\s)[@＠]\S", body)
        else:
            ambiguous = any(re.search(r"(?:^|\s)[@＠]" + re.escape(n) + r"(?=\s|$)", body)
                            for n in others if n) if "@" in body or "＠" in body else False
        if not ambiguous:
            return True, body
        break
    return False, text


def at_ids(row, *, include_all=False):
    """Only the native source field is trusted. None denotes absent metadata."""
    raw = row.get("msgsource") or row.get("source")
    if not raw:
        return None
    invalid = None if include_all else ()
    text = records.content(raw).strip().lstrip("\ufeff")
    if not text or len(text) > 65536 or "<!" in text.replace("<![CDATA[", ""):
        return invalid
    try:
        # Some SDKs prepend a non-XML marker, or expose only the direct list element.
        root = ElementTree.fromstring(text[text.index("<"):])
    except (ElementTree.ParseError, ValueError):
        return invalid
    if root.tag not in ("msgsource", "atuserlist"):
        return invalid
    nodes = root.findall("atuserlist") if root.tag == "msgsource" else [root]
    if not nodes:
        return None
    if len(nodes) != 1 or len(nodes[0]):
        return invalid
    parts = html.unescape(nodes[0].text or "").split(",")
    return tuple(dict.fromkeys(v.strip() for v in parts
                               if v.strip() and (include_all or v.strip().casefold() != "notify@all")))


def _group_address(scope, row, directory, text):
    ids = at_ids(row)
    if ids is not None:
        if scope.account not in ids or scope.account.casefold() == "notify@all":
            return False, text
        # Never strip someone else's name when the native list includes multiple addressees.
        if len(ids) > 1 or text.count("@") > 1:
            return True, text
        # A remark can contain spaces. The native delimiter ends it unambiguously.
        body = re.sub(r"^@[^@\r\n\u2005]{1,256}\u2005|^@\S+(?=\s|$)", "", text, count=1)
        if body == text:
            body = re.sub(r"\s@\S+$", "", text, count=1)
        return True, _trim(body)
    return _address(text, directory.unique(scope.account),
                    (n for user, names in directory.aliases.items() if user != scope.account for n in names))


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
    text = _trim(content) if isinstance(content, str) else ""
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
                text = _trim(rest)
        if not sender or sender == scope.account or sender == scope.peer:
            return None
    kind = row.get("type")
    if not isinstance(kind, str):
        raise Rejected("invalid_kind")
    reply, images, incomplete = "", (), False
    link, description = "", ""
    files = ()
    if (scope.kind == "group" and kind in ("文件", "文件/链接/卡片", "卡片")
            and (doc := documents.card(text))):
        kind, text, files = "file", "[文件]", (doc.name,)
    elif kind in _TYPES:
        kind, text = _TYPES[kind]
    elif kind in _CARDS:
        item = records.record(text)
        if item and item.entries:
            kind, text = "card", records.material(item)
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
            addressed, text = _group_address(scope, row, directory, text)
        if reply:
            verified = resolve(reply)
            if verified:
                addressed, reply = True, verified
    card,nickname = directory.public_names.get(sender, ("",""))
    return Message(row_key(row), sender, text, timestamp(row), addressed=addressed, kind=kind,
                   reply_to=reply, author=directory.display(sender)[:256],
                   group_card=card, nickname=nickname, files=files,
                   images=images, images_incomplete=incomplete, link=link, description=description)
