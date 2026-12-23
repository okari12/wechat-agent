"""Public values for the application boundary. Times are UTC milliseconds."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from hashlib import sha256
from uuid import uuid4

MAX_SHARE_IMAGES = 12
MAX_VIDEO_CANDIDATES = 4


class Rejected(ValueError):
    """A bounded public error code, never a user-provided value."""

    def __init__(self, code, *, field=""):
        super().__init__(code)
        self.field = field


def native_media(kinds):
    """Proof of the observed WeChat shape, separate from input byte hashes."""
    kinds = list(kinds)
    if (not kinds or kinds == ["video"] or kinds == ["text"] or kinds.count("image") > MAX_SHARE_IMAGES
            or kinds.count("video") > MAX_SHARE_IMAGES or len([k for k in kinds if k != "text"]) > MAX_SHARE_IMAGES + 1
            or "text" in kinds[1:] or any(k not in ("text", "image", "video") for k in kinds)):
        raise Rejected("invalid_packet")
    return {"method": "native_card" if len(kinds) > 1 else "native_image", "parts": kinds}


class MissingCapability(Rejected):
    """Keep registry metadata separate from the fixed failure code."""
    def __init__(self, code, feature):
        super().__init__(code)
        self.feature = feature


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _fields(entries):
    data = dict(entries)
    if len(data) != len(entries):
        raise Rejected("duplicate_field")
    return data


def parse(raw: str, *, max_chars: int = 8192) -> dict:
    if not isinstance(raw, str) or len(raw) > max_chars:
        raise Rejected("invalid_output")
    try:
        value = json.loads(raw, object_pairs_hook=_fields)
        if not isinstance(value, dict):
            raise Rejected("invalid_output")
        encode(value).encode("utf-8")
        return value
    except (ValueError, RecursionError):
        raise Rejected("invalid_output") from None


def digest(*parts) -> str:
    return sha256(encode(parts).encode("utf8")).hexdigest()


def identity() -> str:
    return uuid4().hex


def identifier(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256 or not value.isprintable():
        raise Rejected("invalid_id")
    return value


@dataclass(frozen=True)
class Withdrawal:
    """Stop one uncommitted request. Never grants an operation on a business object."""
    parent: str
    text: str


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
    group_card: str = ""
    nickname: str = ""
    files: tuple[str, ...] = ()

    def payload(self):
        """Keep old envelopes stable when public profile metadata isn't available."""
        fields = asdict(self)
        for key in ("group_card", "nickname", "files"):
            if not fields[key]:
                fields.pop(key)
        return fields

    def checksum(self):
        # A later address book refresh cannot replace the identity observed on first acceptance.
        fields = self.payload()
        fields.pop("group_card", None)
        fields.pop("nickname", None)
        return digest(fields)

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
        if self.images and (
            self.kind != "card"
            or any(not _part(p) for p in self.images)
            or len(set(self.images)) != len(self.images)
        ):
            raise Rejected("invalid_images")
        object.__setattr__(self, "images", tuple(self.images))
        if type(self.files) not in (list, tuple) or bool(self.files) != (self.kind == "file"):
            raise Rejected("invalid_media")
        if self.files:
            from .documents.formats import MAX_FILES, extension

            if len(self.files) > MAX_FILES or self.text not in ("", "[文件]") or self.reply_to:
                raise Rejected("invalid_media")
            object.__setattr__(self, "files", tuple(f"{i}.{extension(name)}" for i, name in enumerate(self.files, 1)))
            object.__setattr__(self, "text", "[文件]")
        if self.kind not in ("text", "card", "bot", "system", "image", "sticker", "voice", "video", "file"):
            raise Rejected("invalid_kind")
        if type(self.at) is not int or not 0 <= self.at < 4_102_444_800_000:
            raise Rejected("invalid_time")
        if type(self.addressed) is not bool or not isinstance(self.text, str) or len(self.text) > 65536:
            raise Rejected("invalid_body")
        if not isinstance(self.author, str) or len(self.author) > 256:
            raise Rejected("invalid_author")
        for name in (self.group_card, self.nickname):
            if not isinstance(name, str) or len(name)>256 or any(c in name for c in ("\x00", "\n", "\r")):
                raise Rejected("invalid_author")
        if (self.group_card or self.nickname) and self.author != (self.group_card or self.nickname):
            raise Rejected("invalid_author")
        if "\x00" in self.text or "\x00" in self.author:
            raise Rejected("invalid_body")
        try:
            self.text.encode("utf-8")
            self.author.encode("utf-8")
            self.nickname.encode("utf-8")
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
    parts: tuple = ()
    address: dict | None = None
