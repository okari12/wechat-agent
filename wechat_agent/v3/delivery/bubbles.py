"""Deterministic conversational bubble splitting for V3 WeChat outbound text replies.

Ported from V2's ``wechat_agent.core.bubbles``: pure, side-effect-free, zero LLM calls.
Never rewrites text content; only splits long multi-sentence casual replies into 2–3
natural WeChat bubbles.
"""

from __future__ import annotations

import re

BUBBLE_MAX_BUBBLES: int = 3
BUBBLE_MIN_TOTAL_CHARS: int = 40
BUBBLE_MIN_FRAGMENT_CHARS: int = 8

_SENTENCE_END_RE = re.compile(r"[！？。～~!?…]")
_SPLIT_RE = re.compile(r"(?<=[！？。～~!?…])|\n[ \t]*\n")
_LIST_LINE_RE = re.compile(r"(?m)^[ \t]*(?:[-*•·]|\d+[.、)])\s+")
_STRUCTURED_PREFIXES = ("🔎", "⏰", "📊", "✅", "⚠️", "⚠", "🚨", "📕", "📺", "🎵", "🐦", "📰")
_WHITESPACE_RE = re.compile(r"\s+")


def _visible_len(text: str) -> int:
    return len(_WHITESPACE_RE.sub("", text))


def split_conversational_bubbles(
    text: str, max_bubbles: int = BUBBLE_MAX_BUBBLES
) -> list[str]:
    """Split one conversational reply into 2~``max_bubbles`` short bubbles.

    Returns ``[text]`` unchanged whenever the reply should stay a single message:
    code fences, URLs, lists, structured prefixes, fewer than two sentence boundaries,
    shorter than ``BUBBLE_MIN_TOTAL_CHARS``, or fewer than two viable segments.
    """
    if not isinstance(text, str) or not text.strip():
        return []
    if max_bubbles < 2:
        return [text]
    max_bubbles = min(max_bubbles, BUBBLE_MAX_BUBBLES)

    stripped = text.strip()
    if (
        "```" in stripped
        or "http://" in stripped
        or "https://" in stripped
        or _LIST_LINE_RE.search(stripped)
        or stripped.startswith(_STRUCTURED_PREFIXES)
    ):
        return [text]
    if len(stripped) < BUBBLE_MIN_TOTAL_CHARS:
        return [text]
    if len(_SENTENCE_END_RE.findall(stripped)) < 2:
        return [text]

    parts = [part.strip() for part in _SPLIT_RE.split(stripped)]
    parts = [part for part in parts if part]
    if len(parts) < 2:
        return [text]

    merged: list[str] = []
    for part in parts:
        if merged and _visible_len(part) < BUBBLE_MIN_FRAGMENT_CHARS:
            merged[-1] += part
        else:
            merged.append(part)
    if len(merged) >= 2 and _visible_len(merged[0]) < BUBBLE_MIN_FRAGMENT_CHARS:
        merged[1] = merged[0] + merged[1]
        merged.pop(0)
    while len(merged) > max_bubbles:
        merged[-2] += merged[-1]
        merged.pop()

    if len(merged) < 2:
        return [text]
    return merged
