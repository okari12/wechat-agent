"""An explicitly requested Responses web search is one source of candidate URLs, never an answer."""

from __future__ import annotations

from functools import partial
from urllib.parse import urlsplit

from .. import diagnostics, share_review
from ..contracts import Rejected
from ..execution.tools import Policy, Tool, schema
from ..public_http import Unsafe, public_url
from . import billing
from .contract import SearchProbe, requested_query

_POLICY = Policy(external=True, exclusive=True, timeout_s=18, max_chars=400)


class Search:
    def __init__(self, public, event):
        self.public = public
        profile = public.turn.native_read
        port = profile.hosted
        if not port or not port.matches(profile) or port.rates != public.turn.budget.rates:
            raise Rejected("hosted_unverified")
        request = event["body"]
        if (
            not public.run["request_key"].startswith("event:")
            or event.get("parts")
            or event.get("binding")
            or event["reply_to"]
            or event.get("record")
            or "://" in request
        ):
            raise Rejected("invalid_query")
        self.query = requested_query(request)
        self.plan = SearchProbe.bind(profile, request, self.query, port.verified_connection)
        self.identity = port.identity
        public.can_fetch = True

    def require(self, db, actions):
        for action in ("search", "read_share", "hosted_search"):
            actions.require(db, self.public.run, action)
        if not callable(getattr(self.public.turn.web, "read_scoped", None)):
            raise Rejected("service_unavailable")
        p = self.public
        billing.preflight(db, p.turn, p.run, self.plan, p.review_text)

    def hints(self):
        return {
            "public_terms": [self.query],
            "search_rule": "仅用一次指定的模型内置搜索，按 query 原样查询。结果只有候选编号和站点。"
            "必须 web_fetch 读取候选原文才能回答。未取得原文就说明结果，不重试付费搜索或更换渠道。",
        }

    def offer(self, actions, observations):
        if self.public.blocked or any(
            o["tool"] == "web_search" and o["result"]["safe_code"] != "invalid_arguments"
            for o in observations
        ):
            return
        spec = schema(
            "web_search",
            "用已验证的模型内置搜索查一次指定公开主题，只返回需要回读的候选来源。",
            {"query": {"type": "string", "enum": [self.query], "description": "已授权的公开查询词。"}},
        )
        yield Tool(
            spec,
            partial(self.perform, actions),
            _POLICY,
            after=self.after,
            bind_choices=True,
            serial=True,
            progress=lambda result: (("candidate", x["ref"]) for x in result.get("candidates", ())),
        )

    def perform(self, actions, args, timeout):
        if args != {"query": self.query}:
            raise Rejected("invalid_arguments")
        p = self.public
        if share_review.screen(p.turn, p.run, text=self.query):
            return p.deny()
        code, urls = billing.perform(p.turn, p.run, actions, self.plan, timeout, review=p.review_text)
        reply = {"safe_code": code}
        if code == "ok":
            candidates = []
            for i, url in enumerate(urls, 1):
                ref, host = f"hit{i}", urlsplit(url).hostname
                if share_review.screen(p.turn, p.run, url=url):
                    return p.deny()
                p.sources[ref] = {"url": url, "title": host}
                candidates.append({"ref": ref, "source": host})
            reply["candidates"] = candidates
        return reply

    def after(self, _args, reply):
        code = reply["safe_code"]
        if code == "result_unknown":
            billing.recover(self.public.turn, self.public.run)
        reply["attempts"] = [diagnostics.attempt("hosted", code)]

    def read(self, url, args, timeout):
        if set(args) != {"ref"}:
            raise Rejected("invalid_arguments")
        host = urlsplit(url).hostname
        page = self.public.turn.web.read_scoped(url, host=host, timeout_s=timeout)
        try:
            resolved = urlsplit(public_url(page.url))
        except Unsafe:
            raise Rejected("search_scope_unavailable") from None
        if resolved.hostname != host or resolved.scheme != "https":
            raise Rejected("search_scope_unavailable")
        return page

    @staticmethod
    def assess(calls):
        searches = [o["result"] for o in calls if o["tool"] == "web_search"]
        if not searches or searches[-1]["safe_code"] == "invalid_arguments":
            return "请按指定的 query 调用一次内置搜索。", "这次没能执行指定的模型内置搜索。"
        code = searches[-1]["safe_code"]
        if code != "ok":
            return "", {
                "result_unknown": diagnostics.WHY["hosted_unknown"] + "。",
                "empty_result": "模型内置搜索没有返回可核实的公开来源，这次没有切换搜索渠道。",
                "budget_exhausted": "当前预算不足以完成内置搜索和原文核验，这次没有发起付费搜索。",
            }.get(code, diagnostics.WHY.get(code, "这次没能完成内置搜索") + "。")
        authorized = {x["ref"] for x in searches[-1]["candidates"]}
        reads = [o["result"] for o in calls if o["tool"] == "web_fetch"]
        if any(
            i["ref"] in authorized and i["coverage"] == "article"
            for r in reads
            if r["safe_code"] == "ok"
            for i in r.get("items", ())
        ):
            return "", ""
        if any(r["safe_code"] == "title_only" or r.get("items") for r in reads):
            return (
                "候选网页没有完整正文，请尝试另一条候选。",
                "内置搜索找到了网页，但只读到摘要或片段，无法核实完整正文。",
            )
        if any(r["safe_code"] == "access_wall" for r in reads):
            return (
                "如有其他候选，请读取其原文。",
                "内置搜索找到了候选网页，但原网页限制访问，没有核实到正文。",
            )
        return "请先用 web_fetch 读取候选来源的正文。", "内置搜索只返回了候选地址，这次没有读到可验证的正文。"
