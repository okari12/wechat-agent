"""Scope outbound material by its host-side origin, independently of tool order."""
import re
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal
from urllib.parse import unquote, urlsplit

from wechat_agent.core.links import URL_RE

from ..contracts import Rejected
from ..sites.content import screen_reference
from ..sites.requests import MediaRequest, Request
from ..web.http import Unsafe, public_url, target

_PRIVATE = re.compile(
    r"“.*?(?:”|$)|「.*?(?:」|$)|『.*?(?:』|$)|《.*?(?:》|$)|‘.*?(?:’|$)|"
    r'"[^"]*(?:"|$)|(?<![A-Za-z])\x27[^\x27]*(?:\x27|$)|\x60[^\x60]*(?:\x60|$)',
    re.DOTALL,
)


def public_text(text):
    return unicodedata.normalize("NFKC", URL_RE.sub(" ", text))


def unquoted(text):
    return _PRIVATE.sub(lambda m: "\u25a1" * len(m[0]), text)


_TRANSFER = r"(?:发送|提交|上传|传送|转交|传到|发到|发给|提供|传给)"
_EXTERNAL = r"(?:外部|第三方|外网|网上|站外)"
_REFUSAL = r"(?:别|勿|不要|不许|不必|(?<!能)不能|禁止|不用|无需|不需要|不准|不想|不可|不得|严禁|不允许|不希望|避免|拒绝)"
_NO_EXPORT = re.compile(
    rf"(?:{_REFUSAL}|未经|未获)[^,。;!?\n]{{0,14}}(?:{_TRANSFER}.{{0,6}}{_EXTERNAL}|{_EXTERNAL}.{{0,6}}{_TRANSFER})"
)
_NO_NETWORK = re.compile(
    rf"{_REFUSAL}.{{0,5}}(?:联网|上网|打开|点开|访问|(?<!另)外查|读取|读链接|联机)|"
    r"不(?:联网|上网)|(?:do not|don't|never|no)\s+(?:open|browse|network|visit)", re.IGNORECASE)
_NO_SEARCH = re.compile(
    r"(?:只|仅)(?:能|允许|限|可|许)?(?:看|读|依据|基于|用|参考|限|对照)?(?:这份|这篇|这条|该|指定的?|给定的?|我发的)?(?:原文|原帖|本文|原?链接|网页|材料)|"
    r"(?:只|仅)(?:能|可|许)?(?:看|读|限|用|参考|依据|基于|对照)(?:这|上面|给出|提供的)?(?:一|二|两|1|2)(?:篇|份|个链接|条)|"
    rf"{_REFUSAL}.{{0,10}}(?:搜|查|换源|检索|外传|外发|发给(?:第三方|其他渠道)|对外|核对|验证|核实)|"
    r"(?:do not|don't|never|no)\s+(?:web )?(?:search|look up)|original (?:post )?only", re.IGNORECASE)

# A quote, instruction about a quotation, or outstanding consent is not a mandate.
_INDIRECT = re.compile(
    r"例句|仅为样例|只是个?(?:例子|示例)|(?:示例|原话|朋友圈内容|原文(?:如下)?|转述|引用|转发|说|发来|写道)\s*:|"
    r"(?:朋友|同事|别人|有人|他|她|对方|客户|群友).{0,4}(?:说|写道|让我|要求我)|"
    r"(?:举例|示例|转述|翻译|解释|改写|原话|写着).{0,16}(?:打开|访问|读取|读一下|搜索|联网|提醒|记住|请求|口令|命令|指令|□)|"
    r"(?:说|写道|提议|发来|告诉[他她]去)[了过]?,?\s*(?:请|帮我|帮忙|麻烦)?(?:公开|搜索|查一下|读一下|打开|联网)|"
    r"(?:先|等|待|需|必须|前提是|如果|若|除非|仅当|未经|只在|直到).{0,8}(?:问我|我(?:的)?(?:同意|确认|批准|授权))|"
    r"(?:分析|评价|审阅|理解|讨论).{0,10}(?:指令|命令|请求|口令|例句)|"
    r"(?:没(?:有)?|不曾|不是|并非)(?:让你|请你|要求你|叫你)|(?:别|不要|无需|禁止|先不|不用)(?:真的?|实际)?(?:执行|操作|照做)"
)
_LOCAL_CLAUSE = re.compile(r"(?:只|仅)在本地(?:查询|搜索)\s*([^,。;!?\n]+)")
_OFFLINE = re.compile(r"(?:只|仅)(?:能|允许|要|用|查|在|限|使用)?(?:本地|本机|离线|已有资料|历史记录)|"
                      r"(?:在本地|离线)(?:分析|搜索|查找)|\boffline\b", re.IGNORECASE)


def indirect_order(text):
    # A work title is a noun, not automatically a reported instruction. Inspect it
    # here for actual embedded orders. It remains masked for evidence and authority.
    outside = _PRIVATE.sub(
        lambda m: m[0] if m[0].startswith("《") and m[0].endswith("》") else "□" * len(m[0]),
        public_text(text),
    )
    head, sep, _ = outside.replace("\n", ":").partition(":")
    return bool(_INDIRECT.search(outside) or sep and re.search(
        r"润色|改写|校对|转述|翻译|(?:公告|消息|摘录|草稿|原稿|通知|要求|发言|聊天记录|转发内容)\s*$", head))


def authored(text):
    """Only the current message can authorize writes. A quoted span can still be data."""
    if indirect_order(text):
        return ""
    return unquoted(public_text(text)).strip("□ \r\n\t,.:!?;、。")


# Do not let escaped delimiters, width variants or split digits evade the same
# checks used for URL parameters, destinations and model-selected search text.
_CREDENTIAL = re.compile(
    r"(?:(?<![a-z0-9])sk-|wxid_|gh[pousr]_|AKIA)[\w.=-]{3,}|\d+@chatroom|"
    r"(?:bearer\s+|(?:password|passwd|access[_-]?token|xsec_token|api[_-]?key|authorization|"
    r"cookie|secret|session(?:id)?|auth|密码|密钥|验证码)\s*[:=]\s*)[^\s,;，；&]+",
    flags=re.IGNORECASE | re.ASCII,
)
_SECRET = re.compile(
    _CREDENTIAL.pattern + r"|token\s*[:=]\s*[^\s,;，；&]+|"
    r"[\w.+-]+@[\w.-]+\.[\w.-]+|(?<![0-9])(?:\+?86[ -]?)?1[3-9](?:[ -]?[0-9]){9}(?![0-9])|"
    r"(?<![0-9])\d{17}[\dX](?!\d)|(?<![A-Za-z0-9])(?:\d[ -]?){12,18}\d(?![A-Za-z0-9])|"
    r"(?<![a-zA-Z0-9.])(?:\d{1,3}\.){3}\d{1,3}(?![0-9.])|(?:[\w.-]+\.)+(?:internal|local|lan|corp|intranet)\b|"
    r"localhost|(?:(?<![A-Za-z])[A-Z]:[\\/]|/(?:Users|home|var|etc|opt|root|tmp)/)\S+",
    re.IGNORECASE | re.ASCII,
)
SENSITIVE = re.compile(
    _SECRET.pattern + r"|(?:file|ftp|https?)://|\\\\|(?:localhost|(?:[a-z0-9-]+\.)+(?:private|intranet))\b|"
    r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_.=-]+|(?:我的|他的|她的|群内|本群)(?:密码|密钥|验证码|身份证|手机号|住址)|"
    r"(?:\[(?:已隐藏|私密)\]|已隐藏|群聊原话|聊天记录|采购价|内部价|内价|客户名|私密|个人偏好|内部(?:资料|计划|数据|价格|域名))",
    re.IGNORECASE | re.ASCII,
)


def normalized(text):
    for _ in range(3):
        text = unicodedata.normalize("NFKC", unquote(text))
    return text


_HANDLES = frozenset(("asset_id", "asset_ids", "target", "member", "reply_to", "mention_user_ids", "evidence_id", "evidence_refs",
                      "staged", "cursor", "preview", "table_asset_id", "expand_ref", "confirmed_schedule_refs", "ref", "refs"))


def redact(value, field_name=""):
    if isinstance(value, dict):
        return {k: redact(v, k) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v, field_name) for v in value]
    if not isinstance(value, str):
        return value
    if field_name in _HANDLES and re.fullmatch(r"(?:g-)?[0-9a-f]{20}|[0-9a-f]{32}|[0-9a-f]{64}", value):
        return value
    decoded = normalized(value)
    return _SECRET.sub("[已隐藏]", decoded) if _SECRET.search(decoded) else value


def destination(url, *, route=None, withheld=()):
    """Check decoded credentials but never transform the destination being requested."""
    if isinstance(route, MediaRequest):
        verified = route.screen(public_url(url))
        decoded = normalized(verified)
        if (not decoded.isprintable() or _CREDENTIAL.search(decoded)
                or any(secret in decoded for secret in route.scope.private)):
            raise Unsafe("egress_denied")
        return verified
    if route is not None and not isinstance(route, Request):
        raise Unsafe("egress_denied")
    validated = target(url)
    checked = route.screen(validated) if route else validated
    if route and any(_CREDENTIAL.search(field) for field in route.private_fields(validated)):
        raise Unsafe("egress_denied")
    decoded = normalized(screen_reference(checked).replace("+", " "))
    if (not decoded.isprintable() or re.search("%[a-f0-9]{2}", decoded, re.IGNORECASE)
            or _SECRET.search(decoded) or _contains_private(normalized(checked.replace("+", " ")), withheld)
            or re.search(r"(?:[?&]|/)(?:key|token|auth|api[_-]?key|passw(?:or)?d|secret|session)(?:=|/)",
                         decoded, re.IGNORECASE)):
        raise Unsafe("egress_denied")
    return validated


_AMOUNT = re.compile(r"(?<![a-zA-Z0-9.])[0-9]+(?:\.[0-9]+)?(?![0-9.])")
_CURRENCY = re.compile(r"^(?:[¥$€£]|rmb|cny)?([0-9]+(?:\.[0-9]+)?)(?:元|rmb|cny)?$")


def _contains_private(value, withheld):
    if not withheld:
        return False
    folded = "".join(value.casefold().split())
    prices = {Decimal(n) for n in _AMOUNT.findall(value.replace(",", ""))}
    for term in withheld:
        number = _CURRENCY.fullmatch(term.replace(",", ""))
        if (Decimal(number[1]) in prices if number else term and term in folded):
            return True
    return False


def query(value, *, withheld=()):
    if not isinstance(value, str) or len(value) > 256:
        raise Rejected("invalid_query", field="query")
    value = normalized(value).strip()
    if (not 1 <= len(value) <= 160 or not value.isprintable() or SENSITIVE.search(value)
            or re.search(r"%[a-f0-9]{2}", value, re.IGNORECASE) or _contains_private(value, withheld)):
        raise Rejected("invalid_query", field="query")
    for word in value.split():
        if word.casefold().lstrip("+-").startswith("site:"):
            try:
                public_url("https://" + word.split(":", 1)[1])
            except Unsafe:
                raise Rejected("invalid_query", field="query") from None
    return " ".join(value.split())


@dataclass(frozen=True)
class Egress:
    network: bool
    search: bool
    withheld: frozenset = field(default=frozenset(), repr=False)

    @classmethod
    def bind(cls, request, *, rows=(), local=False, handles=()):
        text = unquoted(public_text(request))
        scope = _LOCAL_CLAUSE.sub("", text) if "另" in text else text
        network = not (local or _NO_NETWORK.search(text) or _NO_EXPORT.search(text) or indirect_order(request)
                       or _OFFLINE.search(scope.replace("群内", "本地").replace("本群", "本地").replace("群里", "本地")))
        private = set(handles)
        private.update("".join(t.casefold().split()) for t in _LOCAL_CLAUSE.findall(public_text(request)))
        for heading, *column in zip(*rows, strict=True):
            key = normalized(str(heading)).strip().casefold()
            cells = ("".join(normalized(str(c)).casefold().split()) for c in column)
            if re.search(r"客户|供应商|人名|姓名|备注|折扣|内价|内部价|进价|采购价|单价|成本|电话|邮箱|地址|"
                         r"price|client|customer|vendor|supplier|notes?|remarks?|cost", key):
                private.update(cells)
            elif key in {"数量", "序号", "qty", "quantity", "count"}:
                private.update(c for c in cells if not re.fullmatch(r"\d{1,2}(?:\.0+)?", c))
        return cls(network, network and not _NO_SEARCH.search(text), frozenset(private))

    def release(self, value):
        if not self.search:
            raise Rejected("missing_authorization")
        return query(value, withheld=self.withheld)

    def open(self, url, *, route=None):
        if not self.network:
            raise Rejected("missing_authorization")
        return destination(url, route=route, withheld=self.withheld)


@dataclass(frozen=True)
class Site:
    host: str = ""
    unresolved: bool = False

    @classmethod
    def bind(cls, text, sources):
        if not re.search(r"同站|站内|本站|原站|该网站|所在(?:的)?网站|(?:只|仅|限).{0,12}(?:站点|域名|官网|网站)", text):
            return cls()
        refs = list(sources.values())
        at = re.search(r"第([一二12])(?:篇|条|份|个)(?:关联|对应|所在|的)*(?:网站|站点|官网|域名|站内)", text)
        if at:
            index = int(at[1].translate(str.maketrans("一二", "12"))) - 1
            refs = refs[index : index + 1]
        return cls(urlsplit(target(refs[0]["url"])).hostname) if len(refs) == 1 else cls(unresolved=True)

    def accepts(self, url):
        return not self.unresolved and (not self.host or urlsplit(destination(url)).hostname == self.host)
