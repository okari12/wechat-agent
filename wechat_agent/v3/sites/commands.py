"""No network during intake. Only a standalone public identifier or a single short carrier."""

import re

from ..policy.egress import SENSITIVE

_BV = re.compile(r"BV1[0-9A-Za-z]{9,10}")
_CARRIER = re.compile(r"##[a-zA-Z0-9_-]{6,48}##|[^a-zA-Z0-9\s\u4e00-\u9fff][a-zA-Z0-9]{8,32}[^a-zA-Z0-9\s\u4e00-\u9fff]")
_PLAIN = re.compile(r"(?<![a-zA-Z0-9_-])[a-zA-Z0-9_-]{8,40}(?![a-zA-Z0-9_-])")


def standalone(text, *, amagi):
    text = text.strip()
    if _BV.fullmatch(text):
        return "https://www.bilibili.com/video/" + text
    if not amagi or len(text) > 180 or "@" in text or "＠" in text or "://" in text or SENSITIVE.search(text):
        return ""
    app = "快手" if "快手" in text else "抖音" if "抖音" in text else ""
    matches = _CARRIER.findall(text)
    if app and ("复制" in text or "打开" in text):
        matches = matches or _PLAIN.findall(text)
    elif not (text.startswith(("ˇ", "##")) and _CARRIER.fullmatch(text)):
        return ""
    if len(matches) != 1:
        return ""
    code = matches[0]
    platform = "kuaishou" if app == "快手" or not app and code.startswith("##") else "douyin"
    # A local dispatch marker, never a network destination. Rechecked against an event on use.
    return f"amagi:{platform}:{code}"
