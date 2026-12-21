"""Redact before shortening evidence, so boundaries never expose half an identifier."""

import re

# Privacy covers URL fragments, parentheses and tracking fields the fetcher does not accept.
_PRIVATE_URL = re.compile(r"https?://[^\s，。；！？]+", re.IGNORECASE)
# CJK prose often abuts a credential without a space. Unicode word boundaries miss these cases.
_PRIVATE_FIELDS = re.compile(
    r"(?<![a-z0-9_])sk-[a-z0-9_.=-]{8,}|wxid_[a-z0-9_]+|(?<![0-9])\d+@chatroom(?![a-z0-9_])"
    r"|(?<!\d)1[3-9]\d{9}(?!\d)|(?<![a-z0-9.])(?:\d{1,3}\.){3}\d{1,3}(?!\d)"
    r"|\bbearer\s+[a-z0-9._~+/=-]{8,}",
    re.IGNORECASE | re.ASCII,
)


def clean(text, limit=128):
    if not isinstance(text, str):
        return ""
    value = " ".join(text.split())
    value = _PRIVATE_URL.sub("[已隐藏]", value)
    value = _PRIVATE_FIELDS.sub("[已隐藏]", value)
    return value.replace("@", "＠")[:limit]


def structured(text):
    """Keep the row and cell layout of the current request, including trailing empty cells."""
    if not any(c in text for c in "\t\n\r"):
        return clean(text, None)
    value = text.replace("\r\n", "\n").replace("\r", "\n")
    return _PRIVATE_URL.sub("[已隐藏]", mask_fields(value))


def mask_fields(value):
    """Mask identifiers across field boundaries before parsing a structured source."""
    def mask(match):
        # A credential may itself span a delimiter. Redact both sides, not the delimiter.
        return re.sub(r"[^\t\n]+", "[已隐藏]", match[0])

    return _PRIVATE_FIELDS.sub(mask, value).replace("@", "＠")


def clip(value, limit):
    """Keep late changes visible and label any gap in the source."""
    if len(value) <= limit:
        return value
    marker = "…（中间省略）…"
    if limit < len(marker) + 2:
        return "…" if limit else ""
    start = (limit - len(marker)) // 2
    end = limit - len(marker) - start
    return value[:start] + marker + value[-end:]


def excerpt(value, limit=128):
    return clip(clean(value, None), limit)


ARTICLE_CHARS = 12_000


def article(value):
    """Keep the ending of an oversized article and distinguish a clipped source from a full read."""
    text = " ".join(value.split()) if isinstance(value, str) else ""
    if len(text) <= ARTICLE_CHARS:
        return text, False
    safe = clean(text, None)
    return clip(safe, ARTICLE_CHARS), len(safe) > ARTICLE_CHARS


def focused(value, limit, query):
    """Keep a verbatim middle passage matching the user's question, with explicit discontinuities."""
    if len(value) <= limit or limit < 120:
        return clip(value, limit)
    from ..recollection.terms import tokens

    wanted = {key for key in tokens(query.casefold()) if len(key) > 1}
    if not wanted:
        return clip(value, limit)
    gap = "…（中间省略）…"
    room = limit - 2 * len(gap)
    edge = room // 4
    span = room - 2 * edge
    best = (0, False, 0)
    for sentence in re.finditer(r"[^。！？.!?\n]{1,160}", value, flags=re.ASCII):
        fragment = sentence[0]
        if sentence.end() <= edge or sentence.start() >= len(value) - edge:
            continue
        matches = wanted.intersection(tokens(fragment.casefold()))
        if not matches:
            continue
        # Prefer distinct query terms over repetition. Ties favor concrete details and later updates.
        best = max(
            best, (len(matches), any(c.isdigit() for c in fragment), (sentence.start() + sentence.end()) // 2)
        )
    if not best[0]:
        return clip(value, limit)
    start = max(edge, min(best[2] - span // 2, len(value) - edge - span))
    if start == edge:
        return value[: edge + span] + gap + value[-edge:]
    if start + span == len(value) - edge:
        return value[:edge] + gap + value[start:]
    return gap.join((value[:edge], value[start : start + span], value[-edge:]))
