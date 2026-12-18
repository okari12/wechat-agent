"""Resolve direct, ambient and planner paths before creating a turn."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Callable, Sequence

from wechat_agent.core.heartflow import Arrival, GroupSignals, HeartflowEngine, HeartflowTrigger, is_pure_emoji_text
from wechat_agent.core.links import extract_urls, message_urls
from wechat_agent.core.preprocess import ParsedInbound
from wechat_agent.rsi import lessons
from wechat_agent.rsi.feedback import Feedback
from wechat_agent.types import InboundEvent

_DISMISS_DIALOG_RE = re.compile(r"^(?:没事了|退下吧?|闭嘴|好了没事|拜拜|先不用了|安静)[。！!~～\s]*$")
_BLIND_MEDIA_PLACEHOLDER_RE = re.compile(
    r"^\[(?:表情包|图片|动画表情|用户发送了一个表情包|用户发送了一张图片|用户发送了一个动画表情[^\]]*|用户发送了一张图片[^\]]*)\]$"
)
_URL_PROMPT_INTENT_RE = re.compile(
    r"[?？]|分析|总结|评价|翻译|解释|对比|帮我|给我|请问|怎么看|什么意思|找一下|查一下|根据你对我的了解|不要粉饰"
)


def _is_auto_url_candidate(text: str, msg_type: str, urls: Sequence[str]) -> bool:
    """Only bare links, share cards, or brief non-directive captions should bypass AgentLoop into auto_url."""
    if not urls:
        return False
    if msg_type == "card":
        return True
    residual = text or ""
    for u in urls:
        residual = residual.replace(u, " ")
    residual = " ".join(residual.split()).strip(" \t\r\n,，.。:：;；!！-—~～")
    if not residual:
        return True
    if len(residual) > 24 or _URL_PROMPT_INTENT_RE.search(residual):
        return False
    return True


def build_dynamic_candidate_terms(
    *,
    self_nick: str,
    persona_aliases: Sequence[str],
) -> tuple[str, ...]:
    """Build dynamic, zero-hardcoded candidate terms from live WeChat `selfNick` + persona frontmatter.

    Used ONLY as a cheap prefilter to decide whether an un-mentioned group message should be
    passed to the LLM `[[SKIP]]` semantic gate (NEVER forces a reply on its own).
    """
    terms: list[str] = []

    def _add(t: str) -> None:
        s = t.strip()
        if len(s) >= 2 and s not in terms:
            terms.append(s)

    for a in persona_aliases:
        _add(a)
    nick = (self_nick or "").strip()
    if nick:
        _add(nick)
        _add(nick[-2:])
    return tuple(terms)


def matches_candidate_terms(text: str, terms: Sequence[str]) -> bool:
    s = (text or "").strip().lower()
    if not s:
        return False
    return any(t.lower() in s for t in terms if t)


@dataclass(frozen=True)
class Route:
    explicit: bool = False
    auto_url: str | None = None
    trigger: HeartflowTrigger | None = None
    stop: str = ""
    suggestion: str = ""
    after_reply: bool = False

    def capture_feedback(self, signals: list[Feedback], scope_id: str, event: InboundEvent, text: str):
        if self.suggestion and lessons.detect_feature_request(text):
            signals.append(Feedback(scope_id, event.event_id, event.sender_id,
                                    "explicit_feature_request", self.suggestion))
        if self.after_reply:
            signal = lessons.detect_feedback_signal(text)
            if signal:
                signals.append(Feedback(scope_id, event.event_id, event.sender_id,
                                        signal, "ambient_post_reply_complaint"))


def arrival(event: InboundEvent, text: str, *, mentioned=False, quote_bot=False,
            has_media: bool | None = None, has_url: bool | None = None) -> Arrival:
    media = bool(event.media) if has_media is None else has_media
    return Arrival(
        at_mono=time.monotonic(), at_wall=time.time(), sender_id=event.sender_id, text=text,
        is_mention=mentioned, is_quote_bot=quote_bot, is_media=media,
        is_bare_image=media and not text.strip(), is_pure_emoji=is_pure_emoji_text(text),
        has_url=bool(extract_urls(text)) if has_url is None else has_url,
    )


def route_message(
    engine: HeartflowEngine, scope_id: str, event: InboundEvent, parsed: ParsedInbound, text: str, *,
    mentioned: bool, quote_bot: bool, command: bool, has_reference: bool,
    stale: bool, has_media: bool, settings: Callable[[], dict], terms: Callable[[], Sequence[str]],
    fold: Callable[[], bool],
) -> Route:
    explicit = mentioned or quote_bot or command
    if not event.is_group or explicit:
        if stale:
            return Route(stop="stale_backlog_skipped")
        if not event.is_group:
            return Route(explicit=explicit)
        engine.note_direct(scope_id)
        target = None
        if (mentioned and not command and not has_reference and not event.media
                and extract_urls(text) == [text.strip()] and settings().get("auto_url_summary")):
            target = text.strip()
        return Route(explicit=True, auto_url=target, suggestion=(
            "group_mention_feature_suggestion" if mentioned or quote_bot else ""
        ))

    if parsed.msg_type == "forward":
        # Inner mentions, URLs and commands belong to the original conversation.
        return Route(stop="ambient_forward")

    if not stale and fold():
        engine.note_arrival(scope_id, arrival(event, text, has_media=has_media))
        return Route(stop="coalesced_into_empty_mention")

    options = settings()
    urls = message_urls(text, parsed.msg_type, getattr(parsed, "card", None))
    target = (
        urls[0]
        if urls
        and options.get("auto_url_summary")
        and _is_auto_url_candidate(text, parsed.msg_type, urls)
        else None
    )
    alias_hit = not target and matches_candidate_terms(text, terms())
    decision = engine.observe(
        scope_id, arrival(event, text, has_url=bool(urls)),
        GroupSignals(
            chime_enabled=bool(options.get("chime_enabled")), free_reply=bool(options.get("free_reply")),
            proactive_enabled=bool(options.get("proactive_enabled")), alias_hit=alias_hit,
            dismiss_dialog=not target and bool(_DISMISS_DIALOG_RE.match(text)), is_stale=stale,
            has_auto_url=bool(target),
            is_blind_placeholder=not event.media and bool(_BLIND_MEDIA_PLACEHOLDER_RE.match(text)),
            mentions_other_only=any(uid and uid != event.account_id for uid in event.mentioned_user_ids),
        ),
    )
    if decision.session_action in ("drop", "ambient"):
        ambient = decision.session_action == "ambient"
        if ambient and not stale:
            engine.finish_turn(scope_id, replied=False)
        return Route(stop=decision.reason, after_reply=ambient and not stale and engine.recent_reply(scope_id, 180))
    return Route(auto_url=target, trigger=decision.trigger,
                 suggestion="group_alias_feature_suggestion" if alias_hit else "")
