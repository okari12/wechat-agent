"""Pure Responses contract. No transport, credentials, conversation state or local tool dispatch."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from ..contracts import Rejected
from ..policy.egress import Egress, Site, public_text, unquoted
from ..policy.egress import query as public_query
from ..sites.services import excludes_x
from ..web.http import Unsafe, public_url
from .capabilities import SEARCH_OUTPUT_LIMIT


def hosted_requested(request):
    """An explicitly selected provider capability cannot silently turn into a different service."""
    text = unquoted(public_text(request)).strip()
    return bool(
        re.match(
            r"^(?:(?:请|只|仅|你|这次|麻烦|帮我|帮忙|能不能|可以|直接)\s*)*"
            r"(?:使用|用|调用|通过|开一下|打开|走)\s*(?:一下|你|你们|你自己|自己|官方|的|这个|模型|API|\s)*"
            r"(?:自带|内置|原生)(?:的|联网|网页|网络|\s)*(?:搜索|检索|搜一下|搜|查一下|查|web_search)",
            text,
            re.IGNORECASE,
        )
    )


def requested_query(request):
    if not Egress.bind(request).search:
        raise Rejected("invalid_query")
    # An explicitly paid probe authorizes exactly one named query.
    match = re.search(
        r"(?:搜索|检索|搜一下|搜|查一下|查|web_search)\s*[:：]?\s*(.+)$",
        unquoted(public_text(request)),
        re.IGNORECASE,
    )
    if not match or "□" in match[1] or re.search(r"提醒|(?:另外|顺便)", match[1]):
        raise Rejected("invalid_query")
    return public_query(re.split(r"[,，;；]", match[1], 1)[0].strip(" 。？！!?"))


def mandate(request):
    """A public clause alone does not authorize payment or dropping a user-imposed scope."""
    if not hosted_requested(request):
        raise Rejected("missing_authorization")
    text = unquoted(public_text(request))
    if re.search(
        r"如果|假如|要是|除非|仅当|先别|暂缓|暂不|再(?:去)?(?:搜|查|执行|调用)|"
        r"(?:先|等|待|需要|经|需|得到).{0,14}(?:确认|同意|批准|授权|问我|回复|报价)|"
        r"(?:多少|要|收|扣|花|付|不|别|禁|限).{0,5}(?:钱|元|费|额度|积分|点数)|"
        r"付费|免费|收费|计费|扣款|报价|预算|费用|成本|"
        r"\b(?:if|unless|wait|confirm|first|free|cost|pay|charge|budget)\b",
        text,
        re.IGNORECASE,
    ):
        raise Rejected("hosted_confirmation")
    if (
        Site.bind(text, {}).unresolved
        or excludes_x(text)
        or re.search(
            r"排除|避开|除外|仅限|只限|只(?:在|搜|查|看|读|选|要来自)|仅(?:在|搜|查|看|读)|"
            r"(?:不要|别|不许|勿|禁止|不用|不准)(?:访问|用|看|去|打开|包括|来自)|"
            r"(?<![a-z0-9_])(?:x|twitter|推特)(?![a-z0-9_])|\b(?:except|exclude|site:|only)\b",
            text,
            re.IGNORECASE,
        )
    ):
        # The hosted service cannot attest to site boundaries on its own egress.
        raise Rejected("search_scope_unavailable")


@dataclass(frozen=True)
class SearchProbe:
    """One isolated public query, subject to a separate connection and billing check."""

    model: str
    query: str = field(repr=False)

    @classmethod
    def prepare(cls, connection, request, query, *, verified_connection, permitted, calls_left):
        if not permitted:
            raise Rejected("missing_authorization")
        if type(calls_left) is not int or calls_left < 1:
            raise Rejected("budget_exhausted")
        return cls.bind(connection, request, query, verified_connection)

    @classmethod
    def bind(cls, connection, request, query, verified_connection):
        """Freeze the request. The runtime checks live permissions and budget inside its write transaction."""
        if connection.protocol != "responses" or verified_connection != connection.primary_key:
            raise Rejected("hosted_unverified")
        mandate(request)
        if public_query(query) != requested_query(request):
            raise Rejected("invalid_query")
        return cls(connection.model, query)

    def body(self):
        return {
            "model": self.model,
            "store": False,
            "stream": True,
            "instructions": "Search once for the supplied public terms. Return references only. Do not expand the query.",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": self.query}]}],
            "tools": [{"type": "web_search"}],
            "tool_choice": "required",
            "parallel_tool_calls": False,
            "max_tool_calls": 1,
            "max_output_tokens": SEARCH_OUTPUT_LIMIT,
            "include": ["web_search_call.action.sources"],
        }

    def inspect(self, response):
        """Never dispatch or retry an observed billable call. Candidate URLs still require verified reads."""
        if (
            response.finish_reason != "stop"
            or response.raw_model != self.model
            or response.tool_calls
            or response.usage_reported is not True
            or len(response.hosted_calls) != 1
            or type(response.input_tokens) is not int
            or type(response.output_tokens) is not int
            or not 0 < response.output_tokens <= SEARCH_OUTPUT_LIMIT
            or response.input_tokens <= 0
            or type(response.cached_input_tokens) is not int
            or not 0 <= response.cached_input_tokens <= response.input_tokens
        ):
            return "result_unknown", ()
        (call,) = response.hosted_calls
        if (
            call.kind != "web_search"
            or call.status != "completed"
            or call.operation != "search"
            or call.queries != (self.query,)
        ):
            return "result_unknown", ()
        candidates = []
        for raw in call.sources:
            if not isinstance(raw, str) or len(raw) > 512 or "?" in raw or "#" in raw:
                continue
            try:
                url = public_url(raw)
            except Unsafe:
                continue
            parsed = urlsplit(url)
            if (
                parsed.scheme != "https"
                or parsed.query
                or parsed.fragment
                or not re.fullmatch(r"[/A-Za-z0-9_.-]{1,160}", parsed.path)
                or re.search(
                    r"token|secret|invite|login|wxid_|sk-|[a-z0-9_-]{28}", parsed.path, re.IGNORECASE
                )
            ):
                continue
            if url not in candidates:
                candidates.append(url)
        return ("ok", tuple(candidates[:5])) if candidates else ("empty_result", ())
