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

    def __post_init__(self):
        identifier(self.key)
        identifier(self.actor)
        if self.reply_to != "":
            identifier(self.reply_to)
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
