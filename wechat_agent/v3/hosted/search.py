"""An explicitly requested Responses web search is one source of candidate URLs, never an answer."""

from __future__ import annotations

from functools import partial
from urllib.parse import urlsplit

from ..activity import diagnostics
from ..contracts import Rejected
from ..execution.tools import Policy, Tool, schema
from ..web import screening as share_review
from ..web.http import Unsafe, public_url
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
        for action in ("search", "web_fetch", "hosted_search"):
            actions.require(db, self.public.run, action)
        if not callable(getattr(self.public.turn.web, "read_scoped", None)):
            raise Rejected("service_unavailable")
        p = self.public
        billing.preflight(db, p.turn, p.run, self.plan)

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
        code, urls = billing.perform(p.turn, p.run, actions, self.plan, timeout)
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
        if code in ("result_unknown", "hosted_meter_anomaly"):
            billing.recover(self.public.turn, self.public.run)
            reply["hint"] = "计费结果未知，不要重试或声称成功。"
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
            return "请按指定的 query 调用一次内置搜索。", ""
        if searches[-1]["safe_code"] != "ok":
            return "", ""
        authorized = {x["ref"] for x in searches[-1]["candidates"]}
        if any(i["ref"] in authorized and i["coverage"] == "article"
               for o in calls if o["tool"] == "web_fetch" and o["result"]["safe_code"] == "ok"
               for i in o["result"].get("items", ())):
            return "", ""
        return "候选地址不能证明正文。请核实原文，读不到就说明缺口。", ""
