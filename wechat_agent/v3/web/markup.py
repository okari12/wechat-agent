"""Bound the observable article, navigation anchors and media hints before agent projection."""

from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from .http import public_url, target


def compact(value, size):
    return " ".join(value.split())[:size]


class _Article(HTMLParser):
    def __init__(self, article_id=""):
        super().__init__()
        self.article_id = article_id
        self.container = ""
        self.ignored = []
        self.title = []
        self.article = []
        self.body = []
        self.description = ""
        self.meta_title = ""
        self.heading = self.login_form = self.widget = False
        self.banner = ""
        self.depth = 0
        self.in_video = False
        self.clips, self.pictures = [], []
        self.links, self.nav_links, self.anchor = [], [], None
        self.nav_depth = 0

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if self.ignored:
            if tag == self.ignored[-1]:
                self.ignored.append(tag)
            return
        is_target_article = bool(self.article_id and not self.depth and fields.get("id") == self.article_id)
        style = "".join((fields.get("style") or "").casefold().split())
        hidden = (not is_target_article
                  and ("hidden" in fields or fields.get("aria-hidden") == "true"
                       or "display:none" in style or "visibility:hidden" in style))
        if hidden or tag in ("script", "style", "noscript", "svg", "template") or (tag == "footer" and not self.depth):
            if tag not in ("area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"):
                self.ignored.append(tag)
            return
        if tag == "nav":
            self.nav_depth += 1
        if self.nav_depth and tag not in ("a", "img"):
            return
        if tag == "iframe":
            src = (fields.get("src") or "").casefold()
            self.widget |= "captcha" in src or "challenges.cloudflare.com" in src
            self.ignored.append(tag)
            return
        if tag in ("form", "div", "section", "main", "button", "dialog"):
            classes = (fields.get("class") or "").casefold().split()
            self.widget |= bool({"cf-turnstile", "h-captcha", "g-recaptcha"}.intersection(classes)
                                or fields.get("id") == "challenge-form" or "data-sitekey" in fields)
        if tag == "title":
            self.heading = True
        if tag == "input" and (fields.get("type") or "").casefold() == "password":
            self.login_form = True
        if tag == "form" and "login" in (fields.get("action") or "").casefold():
            self.login_form = True
        if self.article_id:
            if not self.depth and fields.get("id") == self.article_id:
                self.container = tag
            if tag == self.container:
                self.depth += 1
        elif tag in ("article", "main"):
            self.depth += 1
        if tag == "a" and fields.get("href") and len(self.links) < 96 and (not self.article_id or self.depth):
            self.anchor = [fields["href"], (fields.get("aria-label") or fields.get("title") or "")[:100],
                           0 if self.nav_depth else self.depth]
        if tag == "img" and self.anchor and not self.anchor[1]:
            self.anchor[1] = (fields.get("alt") or "")[:100]
        if self.nav_depth:
            return
        if tag == "video":
            self.in_video = True
        if tag in ("source", "video") and self.in_video and len(self.clips) < 8:
            self.clips.append(fields.get("src"))
        if tag == "img" and self.depth and len(self.pictures) < 16:
            lazy = fields.get("data-src") if self.article_id else None
            self.pictures.append(lazy or fields.get("src"))
        if tag == "meta":
            name = (fields.get("property") or fields.get("name") or "").lower()
            value = fields.get("content") or ""
            if name in ("og:video", "og:video:url", "og:video:secure_url", "twitter:player:stream") and len(self.clips) < 8:
                self.clips.append(value)
            if name in ("og:image", "og:image:url", "twitter:image") and len(self.pictures) < 16:
                self.pictures.append(value)
            if name == "og:title":
                self.meta_title = value
            if name in ("description", "og:description"):
                self.description = value

    def handle_endtag(self, tag):
        if self.ignored:
            if tag == self.ignored[-1]:
                self.ignored.pop()
            return
        if tag == "a" and self.anchor:
            if not self.nav_depth:
                self.links.append(self.anchor)
            elif len(self.nav_links) < 24:
                self.nav_links.append(self.anchor)
            self.anchor = None
        if self.nav_depth:
            if tag == "nav":
                self.nav_depth -= 1
            return
        if tag == "video":
            self.in_video = False
        if tag == "title":
            self.heading = False
        if (tag == self.container if self.article_id else tag in ("article", "main")):
            self.depth = max(0, self.depth - 1)
            if not self.depth:
                self.container = ""

    def handle_data(self, value):
        if self.ignored:
            return
        if self.anchor and len(self.anchor[1]) < 100:
            self.anchor[1] += " " + value[:100]
        if self.nav_depth:
            return
        if self.heading:
            self.title.append(value)
        else:
            self.body.append(value)
            if self.depth:
                self.article.append(value)
            elif not self.article and len(self.banner) < 200:
                self.banner += value.strip()[:200]


def _links(url, entries):
    """Prefer the actual article, then same-host links. Never propagate ambient share parameters."""
    result = {}
    for raw, name, depth in entries:
        label = compact(name, 80)
        if not label or raw.startswith("#") or len(raw) > 2048:
            continue
        try:
            address = target(urljoin(url, raw))
        except ValueError:
            continue
        if address != url and address not in result:
            result[address] = (not depth, urlsplit(address).hostname != urlsplit(url).hostname, label)
    return tuple((result[key][2], key) for key in sorted(result, key=lambda x: result[x][:2])[:32])


def _assets(url, links):
    candidates = []
    for link in links:
        if not link or len(link) > 2048:
            continue
        try:
            resolved = public_url(urljoin(url, link))
        except ValueError:
            continue
        if resolved != url and resolved not in candidates:
            candidates.append(resolved)
    return candidates
