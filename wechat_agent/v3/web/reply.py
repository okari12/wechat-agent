"""Evidence and citation checks. Only the model writes the public answer."""

import re
import unicodedata
from decimal import Decimal

from ..contracts import Rejected
from . import screening as share_review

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
    if not any(o["result"].get("items") for o in observations if o["tool"] in ("web_fetch", "web_search", "browser")):
        return ""
    claims = _amounts(_normalize(reply))
    sources = set()
    for step in observations:
        if step["tool"] not in ("web_fetch", "web_search", "browser") or step["result"].get("preview"):
            continue
        for item in step["result"].get("items", ()):
            title, body = _normalize(item.get("title", "")), _normalize(item.get("text", ""))
            if name in title or name in body:
                sources.update(_amounts(body))
    if claims - sources:
        return "conflict"
    return "" if sources else "missing"


def assess(public, observations):
    calls = [o for o in observations if o["tool"] in ("web_fetch", "web_search", "browser")
             and not o["result"].keys() & {"local", "data"} and
             ("preview" not in o["result"] or "ref" in o["result"])]
    results = [o["result"] for o in calls]
    if public.blocked or any(r["safe_code"] == "policy_denied" for r in results):
        raise Rejected("policy_denied")
    if public.hosted:
        return public.hosted.assess(calls)
    if public.must_fetch and not any(o["result"].get("verified_media") for o in observations):
        unread = {ref for ref in public.sources if ref.startswith("link")} - {r.get("ref") for r in results}
        if unread:
            return "指定来源还没读，请先核实。", ""
    if results and public.must_fetch and "link2" in public.sources:
        expanded = {r.get("expanded_from") for r in results}
        if any(i.get("expand_ref") not in expanded for r in results for i in r.get("items", ())
               if i.get("expand_ref") and i["ref"].startswith("link")):
            return "原文已缩短，先按 expand_ref 复核段落里的修订和条件。", ""
    return "", ""


def compose(public, observations, text):
    seen = any(o["tool"] in ("web_fetch", "web_search", "browser")
               or isinstance(data := o["result"].get("data"), dict) and data.get("untrusted")
               for o in observations)
    if (seen or public.access.reuse) and share_review.screen(public.turn, public.run, text=text):
        raise Rejected("policy_denied")
    marker = "[参考来源]"
    if marker not in text:
        return text
    items = [i for o in observations if o["tool"] in ("web_fetch", "web_search", "browser")
             for i in o["result"].get("items", ())]
    chosen = set(public.workspace.chosen or ())
    refs = {r["source_ref"] for o in observations if "source_ref" in (r := o["result"])
            and chosen.intersection(r.get("asset_ids", ()))}
    if refs:
        items = [i for i in items if i["ref"] in refs and i["coverage"] == "article"]
    items.sort(key=lambda i: i["coverage"] != "article")
    sources = dict.fromkeys(i.get("citation") or i["source"] for i in items)
    urls = "\n".join(list(sources)[:3])
    head, _, tail = text.partition(marker)
    tail = tail.replace(marker, "")
    return (head + (urls if len(head + urls + tail) <= 2000 else "") + tail).strip()


def direct_share(public, observations):
    """Deliver an automatic share directly from verified content without calling a model."""
    if not public.auto or not observations:
        return None
    result = observations[-1]["result"]
    if public.blocked or result.get("safe_code") == "policy_denied":
        raise Rejected("policy_denied")
    items = result.get("items") or ()
    assets = [a for a in result.get("assets", ()) if a.get("asset_id")]
    selected = ()
    if public.access.can_deliver and assets:
        limit = public.access.limit
        picked, imgs, vids = [], 0, 0
        for a in assets:
            if a.get("kind") == "video":
                if vids < max(1, limit) and len(picked) < limit + 1:
                    picked.append(a["asset_id"])
                    vids += 1
            elif imgs < limit and len(picked) < limit + 1:
                picked.append(a["asset_id"])
                imgs += 1
        selected = tuple(picked)
    parts = []
    if items:
        meta = (items[0].get("meta") or "").strip()
        title = (items[0].get("title") or "").strip()
        body = (items[0].get("text") or "").strip()
        if meta:
            parts.append(meta)
        if title and title not in meta:
            parts.append(f"标题：{title}" if meta else f"【{title}】")
        if body and body not in (title, "-"):
            parts.append(body[:600] + ("…" if len(body) > 600 else ""))
    text = "\n".join(parts).replace("@", "＠").strip()
    if not text and not selected:
        return "", ()
    if text and share_review.screen(public.turn, public.run, text=text):
        raise Rejected("policy_denied")
    if selected:
        public.workspace.shown.update(selected)
        public.workspace.chosen = list(selected)
    return text, selected
