"""Deterministic conversational bubble splitting for group-chat outbound replies.

Pure, side-effect-free helpers: identical input always yields identical output.
No LLM calls and no randomness. Splitting never rewrites the original text; it only
folds whitespace at the chosen boundaries.
"""

from __future__ import annotations

import re

BUBBLE_MAX_BUBBLES: int = 3
BUBBLE_MIN_TOTAL_CHARS: int = 40
BUBBLE_MAX_TOTAL_CHARS: int = 280
BUBBLE_MIN_FRAGMENT_CHARS: int = 8

_SENTENCE_END_RE = re.compile(r"[！？。～~!?…]")
_SPLIT_RE = re.compile(r"(?<=[！？。～~!?…])|\n[ \t]*\n")
_LIST_LINE_RE = re.compile(r"(?m)^[ \t]*(?:[-*•]|\d+[.、)])\s+")
_STRUCTURED_PREFIXES = ("🔎", "⏰", "📊", "✅", "⚠️", "⚠", "🚨")
_WHITESPACE_RE = re.compile(r"\s+")


def _visible_len(text: str) -> int:
    return len(_WHITESPACE_RE.sub("", text))


def split_conversational_bubbles(
    text: str, max_bubbles: int = BUBBLE_MAX_BUBBLES
) -> list[str]:
    """Split one conversational reply into 2~``max_bubbles`` short bubbles.

    Returns ``[text]`` (unchanged) whenever the reply must stay a single message:
    empty text, rich/structured content (code fences, lists, URLs, structured
    announcement prefixes), fewer than two sentence boundaries, too short, or
    fewer than two non-empty segments after merging. Empty/whitespace-only input
    returns ``[]`` because there is nothing to send.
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
    if len(stripped) < BUBBLE_MIN_TOTAL_CHARS or len(stripped) > BUBBLE_MAX_TOTAL_CHARS:
        return [text]
    if stripped.count("\n\n") >= 3:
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
    # A leading fragment too short to stand alone belongs with the next sentence.
    if len(merged) >= 2 and _visible_len(merged[0]) < BUBBLE_MIN_FRAGMENT_CHARS:
        merged[1] = merged[0] + merged[1]
        merged.pop(0)
    # Fold any extra tail segments into the final bubble instead of dropping them.
    while len(merged) > max_bubbles:
        merged[-2] += merged[-1]
        merged.pop()

    if len(merged) < 2:
        return [text]
    return merged
