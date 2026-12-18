"""Redact before shortening evidence, so boundaries never expose half an identifier."""

import re


def clean(text, limit=128):
    if not isinstance(text, str):
        return ""
    value = " ".join(text.split())
    value = re.sub(r"https?://\S+|(?<!\w)sk-[\w.=-]{8,}|wxid_\w+|\b\d+@chatroom\b"
                   r"|(?<!\d)1[3-9]\d{9}(?!\d)|\b(?:\d{1,3}\.){3}\d{1,3}\b", "[已隐藏]", value, flags=re.I)
    return value.replace("@", "＠")[:limit]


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
