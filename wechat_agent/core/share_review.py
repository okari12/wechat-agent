"""Closed vocabulary shared by the link checker, its cache and private diagnostics."""
from __future__ import annotations

from dataclasses import dataclass

from wechat_agent.core.decisions import InvalidDecision, decision_object

# Only these codes can survive the model boundary. No generated explanation, excerpt or URL.
REASONS = {
    "safe": ("clear",),
    "cn_politics": ("political_figure", "political_event", "political_issue"),
    "explicit_sexual": ("explicit_act", "explicit_nudity", "explicit_material"),
    "minor_safety": ("sexualized_minor",),
    "sexual_services": ("sexual_solicitation",),
    "excluded_topic": ("configured_topic",),
    "unknown": ("insufficient_evidence",),
}
CATEGORIES = {reason: category for category, reasons in REASONS.items() for reason in reasons}
ERRORS = frozenset({"review_invalid", "review_unavailable", "review_media_missing", "review_uncategorized"})
STAGES = frozenset({"review_rule", "review_model", "review_cache", "review_input"})
SOURCES = frozenset({"text", "image", "video_frame", "unknown"})


@dataclass(frozen=True)
class ReviewDecision:
    reason: str
    source: str

    @property
    def category(self) -> str:
        return CATEGORIES[self.reason]

    @property
    def action(self) -> str:
        return {"safe": "allow", "unknown": "unknown"}.get(self.category, "skip")

    @property
    def status(self) -> str:
        return {"allow": "ok", "skip": "rejected", "unknown": "uncertain"}[self.action]

    @classmethod
    def parse(cls, raw: str, *, topics: str, visuals: tuple[str, ...]) -> ReviewDecision:
        obj = decision_object(raw)
        if set(obj) != {"action", "category", "reason", "source"} or not all(
            isinstance(value, str) for value in obj.values()
        ):
            raise InvalidDecision("malformed")
        result = cls(obj["reason"], obj["source"])
        if (result.reason not in CATEGORIES or obj["category"] != result.category
                or obj["action"] != result.action or result.category not in categories(topics)):
            raise InvalidDecision("inconsistent")
        if result.source not in (("text", *visuals) if result.action == "skip" else ("unknown",)):
            raise InvalidDecision("missing_source")
        return result

    @classmethod
    def from_cache(cls, data: dict) -> ReviewDecision | None:
        reason, source = data.get("reason"), data.get("source")
        if not isinstance(reason, str) or reason not in CATEGORIES or not isinstance(source, str):
            return None
        result = cls(reason, source)
        return result if result.action == "skip" and source in SOURCES - {"unknown"} else None


def categories(topics: str) -> dict:
    choices = REASONS.copy()
    if "中国政治" not in topics:
        choices.pop("cn_politics")
    if topics.strip() == "中国政治":
        choices.pop("excluded_topic")
    return choices


def output_contract(topics: str, visuals: tuple[str, ...]) -> str:
    choices = "；".join(f"{category} 对应 {' 或 '.join(reasons)}" for category, reasons in categories(topics).items())
    sources = "、".join(dict.fromkeys(("text", *visuals)))
    return (
        '只输出一个 JSON 对象，严格包含 action、category、reason、source 四个字符串字段。'
        '所有字段只用下面的小写英文代码，禁止原文、解释、Markdown 和附加字段。'
        f'category 与 reason 必须配对。{choices}。'
        '符合任一禁区时 action 为 skip，选择最具体的一项，'
        f'source 为实际命中的材料类型之一（{sources}），文字含标题、正文、引用和账号信息。'
        '不确定时 action 和 category 均为 unknown。其余内容 action 为 allow，category 为 safe。'
        'allow 和 unknown 的 source 均为 unknown。'
        '允许时的格式为 {"action":"allow","category":"safe","reason":"clear","source":"unknown"}。'
    )
