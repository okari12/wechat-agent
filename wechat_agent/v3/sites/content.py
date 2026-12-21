"""Site evidence requirements. These rules confer no extra network access."""

import re
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit


@dataclass(frozen=True)
class ContentRule:
    blocked: bool = False
    article_id: str = ""
    site: str = ""

    def is_wall(self, text):
        if not self.article_id or len(text) > 600:
            return False
        return bool(
            re.search(r"请(?:先)?完成(?:安全|人机)?验证|(?:环境|访问)异常.{0,40}(?:去验证|继续访问)", text)
        )

    def is_interstitial(self, title, text):
        """Do not upgrade account sign-up forms and visitor checks to article bodies."""
        if len(text) > 1200:
            return False
        if self.site == "social":
            banner = re.search(
                r"join today|see what.s happening|现在加入|立即加入|立即注册", text, re.IGNORECASE
            )
            controls = re.findall(
                r"\b(?:create account|log in|sign up|sign in)\b|创建账号|登录|注册", text, re.IGNORECASE
            )
            return bool(len(controls) >= 2 and (banner or re.match(r"^(?:X|Twitter)\s*[-–—]", title)))
        if self.site == "visitor":
            return bool(
                re.fullmatch(r"(?:sina visitor system|微博访客系统)", title.strip(), re.IGNORECASE)
                or re.search(r"微博访客系统.{0,30}(?:验证|请稍候)|正在验证身份.{0,15}请稍候", text)
            )
        return False


def _wechat(path: str):
    route = unquote(path).rstrip("/").lower()
    if route.startswith(("/mp/wappoc_appmsgcaptcha", "/mp/verify", "/mp/captcha")):
        return ContentRule(blocked=True)
    if route == "/s" or route.startswith(("/s/", "/mp/appmsg")):
        return ContentRule(article_id="js_content")
    return ContentRule()


_RULES = {"mp.weixin.qq.com": _wechat}


def content_rule(url: str) -> ContentRule:
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    for suffix, site in (
        ("x.com", "social"),
        ("twitter.com", "social"),
        ("weibo.com", "visitor"),
        ("weibo.cn", "visitor"),
        ("visitor.sina.com.cn", "visitor"),
    ):
        if host == suffix or host.endswith("." + suffix):
            return ContentRule(site=site)
    rule = _RULES.get(parsed.hostname)
    return rule(parsed.path) if rule else ContentRule()


def challenge_url(url):
    """An actual challenge destination, not an SDK name, query value or an article slug."""
    target = urlsplit(url)
    path = unquote(target.path).casefold().strip("/")
    first = path.partition("/")[0]
    return (content_rule(url).blocked or path.startswith("cdn-cgi/challenge-platform/")
            or path == "cdn-cgi/challenge-platform"
            or first in ("captcha", "recaptcha", "hcaptcha", "challenge", "verify")
            or path.rpartition("/")[2] in ("captcha", "recaptcha", "hcaptcha")
            or target.hostname == "challenges.cloudflare.com")


def public_permalink(url):
    """Map only stable public article paths. Never send titles, query strings or fragments to an index."""
    try:
        parsed = urlsplit(url)
    except (ValueError, TypeError):
        return ""
    if parsed.scheme != "https" or parsed.netloc.lower() not in ("x.com", "weibo.com"):
        return ""
    path = parsed.path.removesuffix("/")
    pattern = (
        r"/i/article/[1-9][0-9]{4,20}"
        if parsed.hostname == "x.com"
        else r"/[1-9][0-9]{2,15}/[A-Za-z0-9]{4,14}"
    )
    if not re.fullmatch(pattern, path) or re.search(r"(?i)(?:token|secret|password|credential|invite)", path):
        return ""
    return "https://" + parsed.hostname + path


def screen_reference(url):
    """A public article/post number is meaningful only in its exact HTTPS route.

    Limit this substitution to the resource ID. Host, publisher and all query data stay subject to inspection.
    Only a verified event's Request may project a site-specific share field before this check.
    """
    return re.sub(
        r"^(https://(?:(?:www\.|mobile\.)?(?:x|twitter)\.com/(?:[A-Za-z0-9_]{1,15}|i/web)/status/|x\.com/i/article/))"
        r"[12][0-9]{18}(?=/?(?:[?#]|$)|/(?:photo|video)/[1-4](?:[?#]|$))",
        r"\1public-id",
        url,
    )


def index_query(permalink, via):
    """Two distinct search strategies, constrained to the same resource after lookup."""
    if not permalink or public_permalink(permalink) != permalink:
        return ""
    if via == "public_permalink":
        return f'"{permalink}"'
    if via == "public_index":
        parsed = urlsplit(permalink)
        return f'site:{parsed.hostname} "{parsed.path.lstrip("/")}"'
    return ""
