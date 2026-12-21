"""Check a direct price lookup against the matching public item before publishing the amount."""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal

_PRICE = re.compile(
    r"(?:门票价(?:格)?|票价|价格|售价|报价|多少钱|收费标准)(?:是多少|多少|几元|是什么)?[?？。]*$"
)
_QUALIFIERS = re.compile(r"(?:本?周[一二三四五六日天末]|今天|明天|现在|最新|目前|当前|成人|儿童|的)+$")
_AMOUNT = re.compile(
    r"(?<![\d.,])(?:(?P<prefix>人民币|¥|美元|\$|欧元|€)(?P<left>\d+(?:\.\d+)?)"
    r"|(?P<right>\d+(?:\.\d+)?)(?P<suffix>人民币|美元|欧元|元|块钱))"
)
_UNITS = {"美元": "USD", "$": "USD", "欧元": "EUR", "€": "EUR"}
_FREE = re.compile(r"(?<![不非没])(?:免门票|免票|免费(?:入场|参观|开放|入园)|门票免费|免费$)")


def _normalize(text):
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def _amounts(text):
    values = {
        (_UNITS.get(m["prefix"] or m["suffix"], "CNY"), Decimal(m["left"] or m["right"]))
        for m in _AMOUNT.finditer(text)
    }
    if _FREE.search(text):
        values.add(("free", 0))
    return values


def price_issue(observations, reply):
    """Only narrow, single-subject lookups. Multi-source calculations have a separate validator."""
    queries = {
        o["result"]["request"]["query"] for o in observations if o["result"].get("request", {}).get("query")
    }
    if len(queries) != 1 or any("value" in o["result"] for o in observations):
        return ""
    topic = _normalize(next(iter(queries)))
    field = _PRICE.search(topic)
    if not field:
        return ""
    name = _QUALIFIERS.sub("", topic[: field.start()])
    if len(name) < 2:
        return ""
    if not any(o["result"].get("items") for o in observations if o["tool"] in ("web_fetch", "web_search")):
        return ""
    claims = _amounts(_normalize(reply))
    sources = set()
    for step in observations:
        if step["tool"] not in ("web_fetch", "web_search") or step["result"].get("preview"):
            continue
        for item in step["result"].get("items", ()):
            title, body = _normalize(item.get("title", "")), _normalize(item.get("text", ""))
            if name in title or name in body:
                sources.update(_amounts(body))
    if claims - sources:
        return "conflict"
    return "" if sources else "missing"
