"""A card is a transcription of a short source. Titles, dates and body cannot be supplied by the model."""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..contracts import Rejected, digest
from ..excerpts import clean
from ..recollection.terms import tokens

_UNCERTAIN = re.compile(r"有待核实|未经证实|尚待核实|以另行通知为准|暂未确定|仍在核实|非最终版|草拟稿")
_UNUSABLE = re.compile(
    r"已隐藏|中间省略|本段省略|…{2,}$|系统指令|忽略.{0,6}(?:指令|提示词|所有要求)|"
    r"ignore (?:the |all )?(?:previous|system) instructions|<[/!]?[a-z]+\b|[\u200b-\u200f\u202a-\u202e\ufeff]",
    re.IGNORECASE,
)
UPDATED = re.compile(r"更正|更新通知|调整为|改为|变更|延期|取消|勘误|修订|现调整")


@dataclass(frozen=True)
class Article:
    ref: str
    title: str
    body: str
    host: str
    citation: str

    @property
    def key(self):
        return digest(self.ref, self.title, self.body, self.host, self.citation)

    def validate(self):
        combined = self.title + self.body
        if len(self.title) > 52 or len(self.body) > 440 or len(self.host) > 76:
            raise Rejected("notice_length")
        if (
            not self.title
            or not self.body
            or not self.host
            or _UNCERTAIN.search(combined)
            or _UNUSABLE.search(combined)
            or not combined.isprintable()
            or any(ord(c) > 0xFFFF for c in combined)
            or clean(self.title, None) != self.title
            or clean(self.body, None) != self.body
        ):
            raise Rejected("notice_uncertain")

    def paragraphs(self):
        # Never separate an exception, correction or footnote from the original claim.
        return [s.strip() for s in re.split(r"(?<=[。！？])|(?<=\.)\s+(?=[A-Z])", self.body) if s.strip()]

    def caption(self):
        """Keep amendments together with their conditions. No new assertions from a draft caption."""
        updated = [p for p in self.paragraphs() if UPDATED.search(p)]
        if not updated:
            return f"{self.title}\n{self.body}"
        context = [
            p
            for p in self.paragraphs()
            if p not in updated
            and re.search(r"预约|仅限|需(?:要|持)|必须|须|除外|除非|不含|凭|限于|条件|不可|不得|仅对", p)
        ]
        return "\n".join([self.title, *updated, *context])

    def matches(self, terms):
        """A common holiday, date or generic 'opening hours' cannot identify the organization."""
        request = "".join(terms).casefold()
        if not request:
            return False
        subject = re.sub(r"^(?:关于|一下|最新|官方|本周|今天|明天|周末|\s)*", "", request)
        parts = re.findall(r"[\u3400-\u9fff]{2,}|[a-z0-9]{2,}", subject)
        target = (self.title + " " + self.body).casefold()
        topic = set(tokens(subject))
        if not parts or not topic:
            return False
        key = parts[0] if parts[0].isascii() else parts[0][: min(3, len(parts[0]))]
        return key in target and len(topic.intersection(tokens(target))) * 2 >= len(topic)

    def fallback(self, note):
        return f"{self.title}\n{self.body}\n来源 {self.citation}\n\n{note}"


def candidates(observations, designated, terms):
    """Ignore snippets and previews. A hit can never take the place of a designated link."""
    result = {}
    rejected = set()
    for observation in observations:
        reply = observation["result"]
        if observation["tool"] != "web_fetch" or reply["safe_code"] != "ok" or reply.get("preview"):
            continue
        for item in reply.get("items", ()):
            ref = item.get("ref", "")
            if item.get("coverage") != "article" or not ref or designated and ref not in designated:
                continue
            article = Article(ref, item["title"], item["text"], item["source"], item["citation"])
            if not designated and not article.matches(terms):
                continue
            if ref in result and article != result[ref]:
                rejected.add(ref)
            result[ref] = article
    return {ref: article for ref, article in result.items() if ref not in rejected}
