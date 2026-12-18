"""Public values for the application boundary. Times are UTC milliseconds."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from uuid import uuid4


class Rejected(ValueError):
    """A bounded public error code, never a user-provided value."""


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(*parts) -> str:
    return sha256(encode(parts).encode("utf8")).hexdigest()


def identity() -> str:
    return uuid4().hex


def identifier(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256 or not value.isprintable():
        raise Rejected("invalid_id")
    return value


@dataclass(frozen=True)
class Scope:
    account: str
    kind: str
    peer: str

    def __post_init__(self):
        identifier(self.account)
        identifier(self.peer)
        if self.kind not in ("group", "dm"):
            raise Rejected("invalid_scope")

    @property
    def key(self):
        return digest(self.account, self.kind, self.peer)


def _part(value):
    if not isinstance(value, str) or not value.isascii() or len(value) > 19:
        return False
    parts = value.split(".")
    return len(parts) <= 5 and all(p.isdecimal() and not p.startswith("0") and 1 <= int(p) <= 512 for p in parts)


@dataclass(frozen=True)
class Message:
    key: str
    actor: str
    text: str
    at: int
    addressed: bool = False
    author: str = ""
    kind: str = "text"
    reply_to: str = ""
    images: tuple[str, ...] = ()
    images_incomplete: bool = False
    link: str = ""
    description: str = ""

    def __post_init__(self):
        identifier(self.key)
        identifier(self.actor)
        if self.reply_to != "":
            identifier(self.reply_to)
        if (not isinstance(self.link, str) or not isinstance(self.description, str)
                or len(self.link) > 2048 or len(self.description) > 1024
                or any(c in self.link + self.description for c in ("\x00", "\r"))
                or (self.link or self.description) and (self.kind != "card" or self.images or not self.link)):
            raise Rejected("invalid_link")
        if type(self.images) not in (tuple, list) or len(self.images) > 24:
            raise Rejected("invalid_images")
        if type(self.images_incomplete) is not bool or self.images_incomplete and self.kind != "card":
            raise Rejected("invalid_images")
        if self.images:
            if self.kind != "card" or any(not _part(p) for p in self.images) or len(set(self.images)) != len(self.images):
                raise Rejected("invalid_images")
        object.__setattr__(self, "images", tuple(self.images))
        if self.kind not in ("text", "card", "bot", "system", "image", "sticker", "voice", "video"):
            raise Rejected("invalid_kind")
        if type(self.at) is not int or not 0 <= self.at < 4_102_444_800_000:
            raise Rejected("invalid_time")
        if type(self.addressed) is not bool or not isinstance(self.text, str) or len(self.text) > 65536:
            raise Rejected("invalid_body")
        if not isinstance(self.author, str) or len(self.author) > 256:
            raise Rejected("invalid_author")
        if "\x00" in self.text or "\x00" in self.author:
            raise Rejected("invalid_body")
        try:
            self.text.encode("utf-8")
            self.author.encode("utf-8")
            self.link.encode("utf-8")
            self.description.encode("utf-8")
        except UnicodeError:
            raise Rejected("invalid_body") from None


@dataclass(frozen=True)
class Job:
    id: str
    revision: int
    rule: dict
    text: str
    period: str
    format: str
    next_at: int
    state: str
    focus: str = ""

    @property
    def ref(self):
        # A calendar advance also invalidates a preview to skip the next occurrence.
        return f"{self.id[:12]}.{self.revision}.{digest(self.next_at)[:8]}"


@dataclass(frozen=True)
class Packet:
    attempt: str
    item: str
    kind: str
    text: str
    asset: str
    number: int
