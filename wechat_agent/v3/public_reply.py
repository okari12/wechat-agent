"""Evaluate coverage and label public citations at the reply boundary."""

from __future__ import annotations

import re

from . import diagnostics, reply_claims, share_review
from .contracts import Rejected
from .excerpts import excerpt
from .submission import Partial

_LOCAL_GAPS = diagnostics.TRANSIENT | {"empty_result", "access_wall", "invalid_query", "invalid_arguments"}


def assess(public, observations, *, local=False, draft=""):
    """Return an actionable gap and a bounded fallback. Never hand model prose out as a receipt."""
    calls = [o for o in observations if o["tool"] in ("web_fetch", "web_search")
             and not o["result"].keys() & {"preview", "local", "data"}]
    if public.hosted:
        return public.hosted.assess(calls)
    if not calls and (not public.must_fetch or any(o["result"].get("verified_original") for o in observations)):
        return "", ""
    results = [o["result"] for o in calls]
    items = [i for r in results for i in r.get("items", ())]
    codes = [r["safe_code"] for r in results]
    if public.blocked or "policy_denied" in codes:
        return "", share_review.DENIED
    grounded = any(o["result"].get("items") or "value" in o["result"] for o in observations)
    partial = grounded or (local and not public.must_fetch and set(codes) <= _LOCAL_GAPS)
    if not items and codes and codes[-1] in ("invalid_arguments", "invalid_query"):
        return results[-1].get("hint", "请修正读取参数。"), "" if partial else "读取参数有误，这次没能完成查证。"
    targets = {ref for ref in public.sources if ref.startswith("link")}
    if "result_unknown" in codes and not items:
        return "", diagnostics.WHY["result_unknown"] + "。"
    if public.must_fetch and targets - {r.get("ref") for r in results}:
        return "指定来源尚未读取，请补读或说明缺口。", "" if items else "这次没有读到指定原文。可以把正文或截图发来。"
    if len(targets) > 1 and any(i.get("expand_ref") for i in items) and not any(r.get("expanded_from") for r in results):
        return "对照多份原文前，先根据 expand_ref 展开节选。", "部分原文不完整，无法可靠对照。"
    if public.quote_missing or len(targets) > 1 and targets - {i["ref"] for i in items if i["coverage"] == "article"}:
        lines = ["引用材料缺失，不能核实差异。" if public.quote_missing else "指定原文不完整，不能核实差异。"]
        if "access_wall" in codes:
            lines.append("部分来源要求登录，未能核实正文。")
        if public.site.unresolved:
            lines.append("网站范围不明确。")
        for ref, entry in {i["ref"]: i for i in items}.items():
            label = ("补搜" if ref not in targets else f"第{ref[4:]}篇") + ("原文" if entry["coverage"] == "article" else "片段")
            lines.append(f"{label}（{entry['source']}）{excerpt(entry['text'],240)}")
        return "", "\n".join(lines)[:1800]
    for r in results:
        if not public.access.clip and r.get("purpose") and (r["purpose"] == "deliver" or reply_claims.visual_claim(draft)):
            reason = r["gaps"][0]["safe_code"]
            return "", Partial("原图未发送。" + (diagnostics.requirement("share_media", reason) or diagnostics.WHY[reason]))
    if items and public.access.clip and not any(r.get("asset_ids") for r in results):
        for r in reversed(results):
            if reason := next((g["safe_code"] for g in r.get("gaps", ()) if g.get("kind") == "video"), ""):
                why = diagnostics.WHY.get(reason, diagnostics.WHY["media_unavailable"])
                source = next((i["citation"] for i in r.get("items", ()) if i.get("citation")), "")
                return "", "视频没有发送，" + why + ("。原链接 " + source if source else "")
        return "请用 focus=video 读取已选来源。", "没有取得可转发的视频，这次没有发送。"
    searched = sum(o["tool"] == "web_search" for o in calls)
    if items:
        blocked = searched == 1 and codes[-1] == "access_wall" and all(i["coverage"] == "snippet" for i in items)
        return "搜索结果受限，请换一种查询。仍打不开只引用摘要。" if blocked else "", ""
    if searched and results[-1].get("alternate_search"):
        return "请按 alternate_search 查同一主题。", "" if partial else "主渠道未取得结果，备用检索尚未完成。"
    retry = "搜索没有结果，请精简关键词再试。" if searched == 1 and codes[-1] == "empty_result" else ""
    if retry or partial:
        return retry, "" if partial else "未找到能核实的公开材料。"
    if "access_wall" in codes:
        return "请按 same_article 查同一篇的公开索引。" if public.retry else "", "原网页限制访问，没有读到正文。可以把正文或截图发来。"
    for code in ("title_only", "read_timeout", "service_unavailable", "permission_denied", "budget_exhausted"):
        if code in codes:
            return "", diagnostics.WHY[code] + "。"
    return "", "读取服务暂时无响应，没拿到可核实的内容。" if set(codes) & diagnostics.TRANSIENT else "这次没有找到可核实的公开材料。"


def check_reply(public, observations, text):
    has_public = public.access.reuse or any(o["tool"] in ("web_fetch", "web_search") for o in observations)
    if has_public and share_review.screen(public.turn, public.run, text=text):
        raise Rejected("policy_denied")


_EXTRA_CITATION = re.compile(
    r"^\s*(?:[·•\-🔗]\s*)?(?:(?:参考|官方|公告|新闻|信息|原文|网页|原始|原公告|活动){0,3}"
    r"(?:原文|链接|来源|网址|出处|资料|公告)\s*[:：]?\s*)?(?:\[已隐藏\]\s*)+[。.]?\s*$"
)


def compose(public, observations, text, *, missing="", media=False):
    items = [
        i
        for o in observations
        if o["tool"] in ("web_fetch", "web_search")
        for i in o["result"].get("items", ())
    ]
    if missing and any(o["result"].get("purpose") for o in observations):
        text = reply_claims.analysis(text, "", unseen=True)
        if not text:
            return missing
    if public.workspace.attribution:
        ref, text = public.workspace.attribution
        items = [i for i in items if i["ref"] == ref and i["coverage"] == "article"]
        if not items:
            raise Rejected("invalid_asset")
    text = "\n".join(line for line in text.splitlines() if not _EXTRA_CITATION.fullmatch(line)).strip()
    if media and not missing and not text.replace("[参考来源]", "").strip():
        return ""
    if not items:
        if any(o["tool"] in ("web_search", "web_fetch") and o["result"]["safe_code"] != "ok" for o in observations):
            missing = "外部资料未能核实，以上仅据本群材料。" + missing
        return text[:1999-len(missing)] + "\n" + missing if missing else text
    note = ""
    coverage = {i["coverage"] for i in items}
    if coverage == {"card"}:
        tried = any(o["tool"] == "web_search" for o in observations)
        note = "原网页限制访问，" + ("公开搜索未能核实，" if tried else "") + "以下仅据分享卡片。\n"
    elif coverage == {"card", "snippet"}:
        note = "未读到指定原文，以下仅据分享卡片和搜索摘要。\n"
    elif "card" in coverage and not any(
        i["ref"].startswith("link") and i["coverage"] != "card" for i in items
    ):
        note = "未读到指定原文，以下依据分享卡片和其他公开来源。\n"
    elif all(i["coverage"] == "snippet" for i in items):
        note = "未读到指定原文，以下仅据搜索摘要。\n" if public.must_fetch else "仅据搜索摘要。\n"
    elif public.must_fetch and not any(i["ref"].startswith("link") for i in items):
        note = "未读到指定原文，以下依据其他公开来源。\n"
    elif not any(i["coverage"] == "article" for i in items):
        note = "只读到了部分内容。\n"
    targets = {ref for ref in public.sources if ref.startswith("link")}
    unread = targets - {i["ref"] for i in items}
    if len(targets) > 1 and unread:
        note = "有 " + str(len(unread)) + " 个指定来源未能核实，以下只依据已读取材料。\n"
        if any(i["ref"].startswith("hit") for i in items):
            note += "补搜结果来自其他来源。\n"
    elif len(targets) > 1 and targets - {i["ref"] for i in items if i["coverage"] == "article"}:
        note = "部分指定来源只读到了片段。\n"
    expanded = [
        i
        for o in observations
        if o["tool"] == "web_fetch" and o["result"].get("expanded_from")
        for i in o["result"].get("items", ())
        if i in items
    ]
    if expanded:
        # The first three posts on a timeline may be unrelated to the post actually opened.
        focused = {i["ref"] for i in expanded}
        items = expanded + [i for i in items if i["ref"] not in focused]
    if not expanded:
        items.sort(key=lambda i: i["coverage"] != "article")
    hosts = list(dict.fromkeys(i.get("citation", i["source"]) for i in items))
    sources = "\n参考来源 " + "\n".join(hosts[:3])
    if missing:
        sources += "\n" + missing
    limit = 2000 - len(note) - len(sources)
    head, marker, tail = text.partition("[参考来源]")
    if marker and not public.workspace.attribution and len(tail) + 2 < limit:
        return note + head.rstrip()[:limit - len(tail) - 2] + sources + "\n\n" + tail.lstrip()
    return note + text.replace("[参考来源]", "")[:limit] + sources
