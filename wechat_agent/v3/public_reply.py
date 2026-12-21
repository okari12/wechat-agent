"""Evidence and citation checks. Only the model writes the public answer."""

from . import share_review
from .contracts import Rejected


def assess(public, observations):
    calls = [o for o in observations if o["tool"] in ("web_fetch", "web_search")
             and not o["result"].keys() & {"preview", "local", "data"}]
    results = [o["result"] for o in calls]
    if public.blocked or any(r["safe_code"] == "policy_denied" for r in results):
        raise Rejected("policy_denied")
    if public.hosted:
        return public.hosted.assess(calls)
    if public.must_fetch and not any(o["result"].get("verified_original") for o in observations):
        unread = {ref for ref in public.sources if ref.startswith("link")} - {r.get("ref") for r in results}
        if unread:
            return "指定来源还没读，请先核实。", ""
    if results and public.must_fetch and len(public.sources) > 1:
        expanded = {r.get("expanded_from") for r in results}
        if any(i.get("expand_ref") not in expanded for r in results for i in r.get("items", ())
               if i.get("expand_ref") and i["ref"].startswith("link")):
            return "原文已缩短，先按 expand_ref 复核段落里的修订和条件。", ""
    return "", ""


def compose(public, observations, text):
    seen = any(o["tool"] in ("web_fetch", "web_search")
               or isinstance(data := o["result"].get("data"), dict) and data.get("untrusted")
               for o in observations)
    if (seen or public.access.reuse) and share_review.screen(public.turn, public.run, text=text):
        raise Rejected("policy_denied")
    marker = "[参考来源]"
    if marker not in text:
        return text
    items = [i for o in observations if o["tool"] in ("web_fetch", "web_search")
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
