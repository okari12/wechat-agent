"""Track independently authorized figures and illustrations until the single submission."""

from __future__ import annotations

import re
from dataclasses import dataclass
from hashlib import sha256

from ..contracts import Rejected
from ..documents.formats import MIME
from ..policy.egress import public_text, unquoted

_REFUSE = r"(?:禁止|(?<!特)别|不要|不用|不许|无需|不必|不想|不能|勿|不可|先不|暂不|暂缓)"
_HOLD = re.compile(
    rf"{_REFUSE}\s*(?:把[^,。;!?\n]{{1,20}}|(?:再|直接|给我|往群里|在群里|自动|公开){{1,2}})?(?:发|展示|贴|附|传|交付|出图)"
    r"|纯文字|只(?:要|用|回复|看)文字|仅限文字|不发(?:给|出来|图|群里|送|布)|不用图|不要图|do not send|don't send"
    r"|(?:等|待|需|先)[^,。;!?\n]{0,10}(?:确认|点头|同意|看过|过目|批准|审核|审一下|允许|说可以|说发)"
    r"|(?:下次|稍后|以后|晚点|过会|明天|到时|才|才能|才可以|之后|确认|允许|同意|点头)(?:再)?(?:给我)?发(?:送|出|图|到|给|来|吧|[。！\s]|$)"
    r"|暂存|草稿|仅供预览|只做预览|只保存|不要公开|私聊|私发|单独给|只给我看|发给(?!我|大家|本群|这个群)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Audience:
    """A generated attachment can only go to the current conversation, immediately."""

    here: bool
    only: bool
    may_read: bool
    may_plot: bool

    @classmethod
    def from_request(cls, text):
        literal = unquoted(public_text(text))
        # A refusal concerns its own action. “别啰嗦，发图” does not prohibit the second clause.
        here = not _HOLD.search(literal.replace("别发文字", "").replace("不要发文字", ""))
        alone = re.search(
            r"只(?:发送|发|要|给)(?:一张|这张)?(?:原图|图|视频)|不用配文|无需文字回复|不需要文字回复|别发文字|不要发文字",
            literal,
        )
        accompanying = any(word in literal for word in ("另附", "附上文字", "解释一下", "介绍一下", "顺便"))

        def refused(action):
            return re.search(rf"{_REFUSE}\s*(?:再|给我|去|自动|直接|额外)?(?:{action})", literal)

        read = not (re.search(r"纯文字|只(?:要|用|回复|看)文字|仅限文字", literal) or refused("图|照片|下载|读取|上传"))
        return cls(here, bool(here and alone and not accompanying), read, here and not refused("图|绘制|画|可视化"))


def deliverable(text):
    return Audience.from_request(text).here


def record_preview(db, row, data):
    if not db.execute(
        "UPDATE rendered_assets SET previewed=1 WHERE s=? AND asset=? AND preview_sha=?",
        (row["s"], row["id"], sha256(data).hexdigest()),
    ).rowcount:
        raise Rejected("invalid_asset")


def submitted(db, run, rows):
    if not all(
        row["source"] == "derived"
        and row["mime"] in ("image/png", *MIME.values())
        and row["run"] == run["id"]
        and row["revision"] == run["revision"]
        for row in rows
    ):
        raise Rejected("invalid_asset")
    for row in rows:
        if not db.execute(
            "UPDATE rendered_assets SET submitted=1 WHERE s=? AND asset=? AND previewed=1 AND submitted=0",
            (run["s"], row["id"]),
        ).rowcount:
            raise Rejected("invalid_asset")


class Products:
    def __init__(self, audience):
        self._owners = {}
        self.audience = audience

    def register(self, kind, producer):
        if producer is None:
            return
        if kind in self._owners:
            raise ValueError("duplicate_renderer")
        self._owners[kind] = producer

    @property
    def capacity(self):
        return len(self._owners) if self.audience.here else 0

    @property
    def latest(self):
        return tuple(p.latest for p in self._owners.values() if p.latest)

    def handles(self):
        return [h for p in self._owners.values() for h in p.handles]

    def verify(self, db, row, handle):
        proof = db.execute(
            "SELECT kind FROM rendered_assets WHERE s=? AND asset=?", (row["s"], row["id"])
        ).fetchone()
        producer = self._owners.get(proof["kind"]) if proof else None
        if not producer or handle not in producer.handles or not self.audience.here:
            raise Rejected("invalid_asset")
        producer.require(db)
